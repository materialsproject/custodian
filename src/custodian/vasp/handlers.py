"""
This module implements specific error handlers for VASP runs. These handlers
try to detect common errors in vasp runs and attempt to fix them on the fly
by modifying the input files.
"""

from __future__ import annotations

import datetime as dt
import filecmp
import logging
import multiprocessing
import os
import re
import shutil
import time
import warnings
from collections import Counter
from math import ceil
from typing import ClassVar

import numpy as np
from monty.io import zopen
from monty.os.path import zpath
from monty.serialization import loadfn
from pymatgen.analysis.molecule_structure_comparator import CovalentRadius
from pymatgen.core.periodic_table import Element
from pymatgen.core.structure import Structure
from pymatgen.io.vasp.inputs import Incar, Kpoints, Poscar, VaspInput
from pymatgen.io.vasp.outputs import Oszicar, Outcar
from pymatgen.io.vasp.sets import MPScanRelaxSet
from pymatgen.transformations.standard_transformations import SupercellTransformation

from custodian.ansible.actions import FileActions
from custodian.ansible.interpreter import Modder
from custodian.custodian import ErrorHandler
from custodian.utils import backup
from custodian.vasp.interpreter import VaspModder
from custodian.vasp.io import load_outcar, load_vasprun
from custodian.vasp.utils import increase_k_point_density, is_valid_poscar

__author__ = (
    "Shyue Ping Ong, William Davidson Richards, Anubhav Jain, Wei Chen, Stephen Dacek, Andrew Rosen, Janosh Riebesell"
)
__version__ = "0.1"
__maintainer__ = "Shyue Ping Ong"
__email__ = "ongsp@ucsd.edu"
__status__ = "Beta"
__date__ = "2/4/13"

VASP_BACKUP_FILES = {
    "INCAR",
    "KPOINTS",
    "POSCAR",
    "OUTCAR",
    "CONTCAR",
    "OSZICAR",
    "vasprun.xml",
    "vasp.out",
    "std_err.txt",
}

# Minimum allowed ratio of an interatomic distance to the sum of the two covalent
# radii. Contacts below this are treated as unphysically close (e.g., ZPOTRF on the
# first ionic step). 0.7 is a conservative heuristic; real bonds are typically >0.85.
MIN_COVALENT_DISTANCE_RATIO = 0.7

# Maximum isotropic linear strain applied in one correction to relieve close contacts.
MAX_CLOSE_CONTACT_STRAIN = 0.1


def _get_covalent_radius(element: Element) -> float | None:
    """Covalent radius in Angstrom, falling back to the atomic radius if unavailable."""
    radius = CovalentRadius.radius.get(element.symbol)
    if radius is None and element.atomic_radius is not None:
        radius = float(element.atomic_radius)
    return radius


def _min_covalent_distance_ratio(structure: Structure) -> float | None:
    """Minimum d_ij / (r_cov_i + r_cov_j) over all site pairs, including periodic images.

    Args:
        structure: Structure to check.

    Returns:
        The minimum ratio, or None if no pair lies within MIN_COVALENT_DISTANCE_RATIO
        of contact (or no radii are known).
    """
    radii = []
    for site in structure:
        try:
            radii.append(_get_covalent_radius(Element(site.specie.symbol)))
        except ValueError:  # e.g., DummySpecies
            radii.append(None)
    known = [r for r in radii if r is not None]
    if not known:
        return None
    # Only pairs closer than threshold * (r_i + r_j) matter, so this cutoff suffices.
    cutoff = MIN_COVALENT_DISTANCE_RATIO * 2 * max(known)
    min_ratio = None
    for i, neighbors in enumerate(structure.get_all_neighbors(cutoff)):
        if radii[i] is None:
            continue
        for nn in neighbors:
            r_j = radii[nn.index]
            if r_j is None:
                continue
            ratio = nn.nn_distance / (radii[i] + r_j)
            if min_ratio is None or ratio < min_ratio:
                min_ratio = ratio
    return min_ratio


# See https://www.vasp.at/wiki/index.php/ALGO. Except for the spelled-out values, only the first letter
# of an electronic-minimisation ALGO matters, so e.g. "F" == "Fast". Conjugate and All are synonymous.
_ALGO_SPELLED_OUT = {"exact", "eigenval", "none", "nothing"}
_ALGO_BY_FIRST_LETTER = {
    "n": "normal",
    "v": "veryfast",
    "f": "fast",
    "a": "all",
    "c": "all",
    "d": "damped",
    "s": "subrot",
}
# Response-function, GW, BSE and ACFDT/RPA values are full names and must not be read by first letter.
_ALGO_MANY_BODY = {
    "chi",
    "tdhf",
    "bse",
    "timeev",
    "acfdt",
    "rpa",
    "acfdtr",
    "rpar",
    "crpa",
    "evgw0",
    "evgw",
    "qpgw0",
    "qpgw",
    "gw0r",
    "gwr",
    "g0w0r",
    "evgw0r",
    "gw0",
    "gw",
    "scgw0",
    "scgw",
}
# vasp.6 variants selecting the vasp.5 Fast/VeryFast algorithms.
_ALGO_OLD = {"old fast": "fast", "of": "fast", "old veryfast": "veryfast", "ov": "veryfast"}
# See https://www.vasp.at/wiki/index.php/ALGO and https://www.vasp.at/wiki/index.php/IALGO.
_IALGO_TO_ALGO = {
    38: "normal",
    48: "veryfast",
    68: "fast",
    58: "all",
    53: "damped",
    90: "exact",
    4: "subrot",
    3: "eigenval",
    2: "none",
}


def _get_algo(incar: Incar) -> str:
    """Return the canonical lowercase ALGO of an INCAR.

    Electronic-minimisation values are resolved by their first letter as VASP does ("F" -> "fast",
    "Conjugate" -> "all"). Exact, Eigenval, None and Nothing are passed through as spelled-out names, as are
    many-body and unrecognised values. If ALGO is absent, a common IALGO is mapped to its ALGO equivalent.
    Otherwise the VASP default "normal" is returned.
    """
    if (algo := incar.get("ALGO")) is None:
        return _IALGO_TO_ALGO.get(incar.get("IALGO"), "normal")
    algo = " ".join(str(algo).lower().split())
    if not algo:
        return "normal"
    if algo in _ALGO_SPELLED_OUT or algo in _ALGO_MANY_BODY:
        return algo
    if algo in _ALGO_OLD:
        return _ALGO_OLD[algo]
    return _ALGO_BY_FIRST_LETTER.get(algo[0], algo)


def _fallback_algo(incar: Incar) -> str:
    """Return a stable ALGO to fall back to.

    ALGO = Fast is not properly supported for hybrids (https://www.vasp.at/wiki/index.php/LHFCALC).
    Meta-GGAs are conservatively kept on ALGO = Normal as well.
    """
    if str(incar.get("METAGGA", "None")).lower() == "none" and not incar.get("LHFCALC", False):
        return "Fast"
    return "Normal"


def _is_potential_only(incar: dict) -> bool:
    """Whether the functional is only a potential (e.g. MBJ), which rules out ALGO = All and Damped.

    The direct optimizers need an energy functional (https://vasp.at/wiki/ALGO).
    """
    return str(incar.get("METAGGA", "None")).upper() in {"MBJ", "LMBJ"} or incar.get("LSFBXC") is True


# BMIX ~ 0 gives linear mixing; 0 itself crashes some VASP versions (https://vasp.at/wiki/AMIX_MAG).
_LINEAR_BMIX = 0.0001


def _linear_mixing(incar: dict, halve: bool = True) -> dict[str, float]:
    """Return the VASP wiki linear-mixing recipe (https://vasp.at/wiki/AMIX_MAG).

    AMIX = 0.2, BMIX = 0.0001 and, for ISPIN = 2, AMIX_MAG = 0.8, BMIX_MAG = 0.0001.

    Args:
        incar: INCAR parameters of the failed run.
        halve: If True, a mixing amplitude already at or below the recipe value is
            halved (the VASP forum advice is to mix more slowly). If False, it is kept.

    Returns:
        dict: INCAR settings to apply.
    """

    def amplitude(key: str, target: float, default: float) -> float:
        current = incar.get(key, default)
        if current > target:
            return target
        return current / 2 if halve else current

    settings = {"AMIX": amplitude("AMIX", 0.2, 0.4), "BMIX": _LINEAR_BMIX}
    if incar.get("ISPIN", 1) == 2:
        settings |= {"AMIX_MAG": amplitude("AMIX_MAG", 0.8, 1.6), "BMIX_MAG": _LINEAR_BMIX}
    return settings


def _uses_linear_mixing(incar: dict) -> bool:
    """Whether the run already uses linear mixing (BMIX, and BMIX_MAG for ISPIN = 2, ~ 0)."""
    if incar.get("BMIX", 1.0) > _LINEAR_BMIX:
        return False
    return incar.get("ISPIN", 1) != 2 or incar.get("BMIX_MAG", 1.0) <= _LINEAR_BMIX


def _correct_grad_not_orth(incar: Incar, errors: set[str], error_count: Counter, directory: str) -> list[dict]:
    """Return corrections for a non-orthogonal EDWAV gradient.

    Without a simultaneous algo_tet, the ladder is: ALGO = Normal if ALGO = All/Damped,
    then a one-off 10% increase in NBANDS, then unrecoverable. At most two corrections are made.

    Args:
        incar (Incar): Current INCAR.
        errors (set[str]): All errors detected in this check.
        error_count (Counter): The handler's error counts. The "grad_not_orth" (corrections made
            without a simultaneous algo_tet) and "grad_not_orth_nbands" (NBANDS increases) counts
            are updated here.
        directory (str): Calculation directory, used to read NBANDS from the OUTCAR.

    Returns:
        list[dict]: Actions to apply.
    """
    fallback = []
    if _get_algo(incar) in {"all", "damped"}:
        fallback = [{"dict": "INCAR", "action": {"_set": {"ALGO": _fallback_algo(incar)}}}]
    # Often coincides with algo_tet, in which case changing ALGO resolves both.
    if "algo_tet" in errors:
        return fallback

    # Otherwise the error is numerical: the wavefunctions lose orthonormality in the Davidson steps.
    # VASP staff have traced it to Intel-compiled VASP on AMD CPUs (https://vasp.at/forum/viewtopic.php?p=25241)
    # and to meta-GGAs restarted from CHGCAR without TAUCAR or too few NBANDS
    # (https://vasp.at/forum/viewtopic.php?p=33191). Moving off ALGO = All/Damped is the fix that works
    # in practice, so it is tried first; more bands are tried once ALGO is already Normal/Fast.
    warnings.warn(
        "EDWAV error reported by VASP without a simultaneous algo_tet error. This has been traced to "
        "Intel-compiled VASP on AMD CPUs, where a GNU or AOCC build avoids it, and, for meta-GGAs restarted "
        "from CHGCAR, to a missing TAUCAR.",
        UserWarning,
    )
    if error_count["grad_not_orth"] >= 2:
        return []
    error_count["grad_not_orth"] += 1
    if fallback:
        # For this crash with ALGO = All from random orbitals, VASP advises converging with
        # ALGO = Normal first, not Fast (https://vasp.at/wiki/Known_issues).
        return [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]
    if error_count["grad_not_orth_nbands"] == 0 and (
        nbands := incar.get("NBANDS") or VaspErrorHandler._get_nbands_from_outcar(directory)
    ):
        error_count["grad_not_orth_nbands"] += 1
        return [{"dict": "INCAR", "action": {"_set": {"NBANDS": max(int(1.1 * nbands), nbands + 1)}}}]
    return []


def _invert_kpoints(kpoints: Kpoints) -> dict:
    """Get the KPOINTS settings that keep the same k-points after the lattice vectors are inverted.

    Args:
        kpoints (Kpoints): The KPOINTS written for the lattice before inversion.

    Returns:
        dict: Settings to apply to the KPOINTS. Empty if the file is still valid as it is, which is
            the case for Cartesian coordinates and for unshifted or half-shifted regular meshes.
    """
    modes = Kpoints.supported_modes
    # Explicit points, line-mode end points and generating vectors given in reciprocal coordinates
    if kpoints.style == modes.Reciprocal or (kpoints.style == modes.Line_mode and kpoints.coord_type == "Reciprocal"):
        return {"kpoints": [[0 - x for x in kpt] for kpt in kpoints.kpts]}
    # A regular mesh shifted by anything other than 0 or 1/2 is not inversion symmetric
    if kpoints.style in {modes.Gamma, modes.Monkhorst} and any(2 * x % 1 for x in kpoints.kpts_shift):
        return {"usershift": [0 - x for x in kpoints.kpts_shift]}
    return {}


class VaspErrorHandler(ErrorHandler):
    """
    Master VaspErrorHandler class that handles a number of common errors
    that occur during VASP runs.

    Args:
        is_monitor (bool):
            This class property indicates whether the error handler is a monitor,
            i.e., a handler that monitors a job as it is running. If a
            monitor-type handler notices an error, the job will be sent a
            termination signal, the error is then corrected,
            and then the job is restarted. This is useful for catching errors
            that occur early in the run but do not cause immediate failure.
        num_sites_kpoint_cutoff (int) :
            The maximum number of atoms in a structure for which increasing the
            k-point density is permitted as a possible error correction.
            Defaults to 50 atoms/structure.
    """

    is_monitor = True
    num_sites_kpoint_cutoff: int = 50

    error_msgs: ClassVar = {
        "tet": [
            "Tetrahedron method fails",
            "tetrahedron method fails",
            "Routine TETIRR needs special values",
            "Tetrahedron method fails (number of k-points < 4)",
            "BZINTS",
        ],
        "ksymm": [
            "Fatal error detecting k-mesh",
            "Fatal error: unable to match k-point",
        ],
        "inv_rot_mat": ["rotation matrix was not found (increase SYMPREC)"],
        "brmix": ["BRMIX: very serious problems"],
        "subspacematrix": ["WARNING: Sub-Space-Matrix is not hermitian in DAV"],
        "tetirr": ["Routine TETIRR needs special values"],
        "incorrect_shift": ["Could not get correct shifts"],
        "real_optlay": ["REAL_OPTLAY: internal error", "REAL_OPT: internal ERROR"],
        "rspher": ["ERROR RSPHER"],
        "dentet": ["DENTET"],  # reason for this warning is that the Fermi level cannot be determined accurately
        # enough by the tetrahedron method
        # https://vasp.at/forum/viewtopic.php?f=3&t=416&p=4047&hilit=dentet#p4047
        "too_few_bands": ["TOO FEW BANDS"],
        "triple_product": ["ERROR: the triple product of the basis vectors"],
        "rot_matrix": ["Found some non-integer element in rotation matrix", "SGRCON"],
        "brions": ["BRIONS problems: POTIM should be increased"],
        "pricel": ["internal error in subroutine PRICEL"],
        "zpotrf": ["LAPACK: Routine ZPOTRF failed", "Routine ZPOTRF ZTRTRI"],
        "amin": ["One of the lattice vectors is very long (>50 A), but AMIN"],
        "zbrent": ["ZBRENT: fatal internal in", "ZBRENT: fatal error in bracketing"],
        # Note that PSSYEVX and PDSYEVX errors are identical up to LAPACK routine:
        # P<prec>SYEVX uses <prec> = S(ingle) or D(ouble) precision
        "pssyevx": ["ERROR in subspace rotation PSSYEVX"],
        "pdsyevx": ["ERROR in subspace rotation PDSYEVX"],
        "eddrmm": ["WARNING in EDDRMM: call to ZHEGV failed"],
        "edddav": ["Error EDDDAV: Call to ZHEGV failed"],
        "algo_tet": ["ALGO=A and IALGO=5X tend to fail"],
        "grad_not_orth": ["EDWAV: internal error, the gradient is not orthogonal"],
        "nicht_konv": ["ERROR: SBESSELITER : nicht konvergent"],
        "zheev": ["ERROR EDDIAG: Call to routine ZHEEV failed!"],
        "eddiag": ["ERROR in EDDIAG: call to ZHEEV/ZHEEVX/DSYEV/DSYEVX failed"],
        "elf_kpar": ["ELF: KPAR>1 not implemented"],
        "elf_ncl": ["WARNING: ELF not implemented for non collinear case"],
        "rhosyg": ["RHOSYG"],
        "posmap": ["POSMAP"],
        "point_group": ["group operation missing"],
        "pricelv": ["PRICELV: current lattice and primitive lattice are incommensurate"],
        "symprec_noise": ["determination of the symmetry of your systems shows a strong"],
        "dfpt_ncore": ["PEAD routines do not work for NCORE", "remove the tag NPAR from the INCAR file"],
        "bravais": ["Inconsistent Bravais lattice"],
        "nbands_not_sufficient": ["number of bands is not sufficient"],
        "hnform": ["HNFORM: k-point generating"],
        "coef": ["while reading plane", "while reading WAVECAR"],
        "set_core_wf": ["internal error in SET_CORE_WF"],
        # VASP 6 boxes this message and wraps it, so match only the part before the wrap
        "kpoints_trans": ["internal error in GENERATE_KPOINTS_TRANS"],
        "read_error": ["Error reading item", "Error code was IERR= 5"],
        "auto_nbands": ["The number of bands has been changed"],
        "ibzkpt": ["not all point group operations"],
        "fexcf": ["supplied exchange-correlation table"],
        "spin_polarized_harris": ["Spin polarized Harris functional dynamics is a good joke"],
    }

    def __init__(
        self,
        output_filename="vasp.out",
        errors_subset_to_catch=None,
        vtst_fixes=False,
        **kwargs,
    ) -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the file where the stdout for vasp
                is being redirected. The error messages that are checked are
                present in the stdout. Defaults to "vasp.out", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
            errors_subset_to_catch (list): A subset of errors to catch. The
                default is None, which means all supported errors are detected.
                Use this to catch only a subset of supported errors.
                E.g., ["eddrmm", "zheev"] will only catch the eddrmm and zheev
                errors, and not others. If you wish to only exclude one or
                two of the errors, you can create this list by the following lines:

                    subset = list(VaspErrorHandler().error_msgs)
                    subset.remove("eddrmm")
                    handler = VaspErrorHandler(errors_subset_to_catch=subset)

            vtst_fixes (bool): Whether to consider VTST optimizers. Defaults to
                False for compatibility purposes, but if you have VTST, you
                would likely benefit from setting this to True.
            **kwargs: Ignored. Added to increase signature flexibility.
        """
        self.output_filename = output_filename
        self.errors: set[str] = set()
        self.error_count: Counter[str] = Counter()
        self.errors_subset_to_catch = errors_subset_to_catch or list(VaspErrorHandler.error_msgs)
        self.vtst_fixes = vtst_fixes
        self.logger = logging.getLogger(type(self).__name__)

    def check(self, directory="./"):
        """Check for error."""
        incar = Incar.from_file(os.path.join(directory, "INCAR"))
        self.errors = set()
        error_msgs = set()
        with zopen(os.path.join(directory, self.output_filename), mode="rt", encoding="utf-8") as file:
            text = file.read()

            # Check for errors
            for err in self.errors_subset_to_catch:
                for msg in self.error_msgs[err]:
                    if text.find(msg) != -1:
                        # this checks if we want to run a charged
                        # computation (e.g., defects) if yes we don't
                        # want to kill it because there is a change in
                        # e-density (brmix error)
                        if err == "brmix" and "NELECT" in incar:
                            continue

                        # Treat auto_nbands only as a warning, do not fail a job
                        if err == "auto_nbands":
                            if nbands := self._get_nbands_from_outcar(directory):
                                try:
                                    outcar = load_outcar(os.path.join(directory, "OUTCAR"))
                                except Exception:  # Can't perform check if Outcar not valid (e.g. file being written)
                                    continue
                                if (nelect := outcar.nelect) and (nbands > 2 * nelect):
                                    warnings.warn(
                                        "NBANDS seems to be too high. The electronic structure may be inaccurate. "
                                        "You may want to rerun this job with a smaller number of cores.",
                                        UserWarning,
                                    )
                            continue

                        self.errors.add(err)
                        error_msgs.add(msg)
        for msg in error_msgs:
            self.logger.error(msg, extra={"incar": incar.as_dict()})
        return len(self.errors) > 0

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        actions = []
        vi = VaspInput.from_directory(directory)

        if "tet" in self.errors:
            actions.append({"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}})

        if "ibzkpt" in self.errors:
            # Discussion here:
            # https://www.vasp.at/forum/viewtopic.php?p=24485
            # ISYM = -1 is left alone, since ISYM = 0 would restore time-reversal symmetry.
            if self.error_count["ibzkpt"] == 0 and vi["INCAR"].get("ISYM", 2) > 0:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})
            elif self.error_count["ibzkpt"] == 1 and vi["INCAR"].get("SYMPREC", 1e-5) > 1e-6:
                actions.append({"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-6}}})
            self.error_count["ibzkpt"] += 1

        if "fexcf" in self.errors:
            # Minimal fixes suggested here, only practical one is CONTCAR --> POSCAR
            # https://www.vasp.at/forum/viewtopic.php?p=14827
            if self.error_count["fexcf"] == 0:
                # First see if last ionic configuration is more stable on rerun
                if is_valid_poscar("CONTCAR", directory):
                    actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
            elif self.error_count["fexcf"] == 1 and vi["INCAR"].get("IBRION", -1) == 1:
                # Try more stable geometry optimization method
                actions.append({"dict": "INCAR", "action": {"_set": {"IBRION": 2}}})
            self.error_count["fexcf"] += 1

        if "dentet" in self.errors:
            # For dentet: follow advice in this thread
            # https://vasp.at/forum/viewtopic.php?f=3&t=416&p=4047&hilit=dentet#p4047

            # This error is caused by using too few k-points with the tetrahedron method.
            # To fix it, try:
            #   1. Center k-point grid at Gamma (required for tetrahedron)
            #   2. Increase k-point density and throw user warning,
            #      provided that the structure has fewer than `num_sites_kpoint_cutoff`
            #      sites in the cell.
            #   3. Use Gaussian smearing and throw user warning

            new_kpoints = {}
            # 1. Re-center grid at Gamma if possible.
            if (uses_kspacing := ("KSPACING" in vi["INCAR"])) and (not vi["INCAR"].get("KGAMMA", True)):
                new_kpoints = {"KGAMMA": True}

            elif (uses_auto_kpoints := (vi["KPOINTS"] is not None and vi["KPOINTS"].num_kpts == 0)) and str(
                vi["KPOINTS"].style
            ) != "Gamma":
                new_kpoints = {"generation_style": "Gamma"}

            if (
                len(vi["POSCAR"].structure) < self.num_sites_kpoint_cutoff
                and (new_kpoints == {})
                and (self.error_count["dentet"] < 2)
                and (uses_kspacing or uses_auto_kpoints)  # type: ignore
            ):
                # 2. Try to increase k-point density consistent with lattice geometry
                # Enforce minimum number of k-points = 4 for tetrahedron method
                new_kpoints = increase_k_point_density(
                    vi["INCAR"]["KSPACING"] if uses_kspacing else vi["KPOINTS"],
                    vi["POSCAR"].structure,
                    min_kpoints=4,
                    force_gamma=True,
                )

                if new_kpoints:
                    warnings.warn(
                        "Your specified k-point density was too low to use with the tetrahedron method. "
                        "The k-point density has been increased, please check that your results "
                        "are not impacted by this change.",
                        UserWarning,
                    )

            if new_kpoints == {}:
                # 3. If the previous fixes could not be applied: change smearing
                actions.append({"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}})
                warnings.warn(
                    "Your specified k-point density was too low to use with the tetrahedron method. "
                    "The smearing method has been changed to Gaussian, please check that your "
                    "results are not impacted by this change.",
                    UserWarning,
                )

            else:
                actions.append({"dict": "INCAR" if uses_kspacing else "KPOINTS", "action": {"_set": new_kpoints}})

            self.error_count["dentet"] += 1

        # Missing AMIN error handler:
        # previously, custodian would kill the job without letting it run if AMIN was flagged
        if "amin" in self.errors and vi["INCAR"].get("AMIN", 0.1) > 0.01:
            actions.append({"dict": "INCAR", "action": {"_set": {"AMIN": 0.01}}})

        if "inv_rot_mat" in self.errors:
            # VASP itself says to increase SYMPREC. VASP staff note that the k-mesh often breaks the
            # symmetry (e.g. even meshes on hexagonal/low-symmetry cells) and recommend an odd mesh:
            # https://vasp.at/forum/viewtopic.php?p=486
            # SYMPREC = 1e-4 can already over-symmetrise the density and 1e-2 should never be used:
            # https://vasp.at/forum/viewtopic.php?p=33600
            # Ladder: 1. MP -> Gamma-centred mesh, 2. SYMPREC x10 (capped at 1e-4), 3. ISYM = 0, 4. give up.
            symprec = vi["INCAR"].get("SYMPREC", 1e-5)
            if vi["KPOINTS"] is not None and vi["KPOINTS"].style == Kpoints.supported_modes.Monkhorst:
                actions.append({"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}})
            elif symprec < 1e-4:
                actions.append(
                    {"dict": "INCAR", "action": {"_set": {"SYMPREC": float(f"{min(symprec * 10, 1e-4):.1e}")}}}
                )
            elif vi["INCAR"].get("ISYM", 2) > 0:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})
            self.error_count["inv_rot_mat"] += 1

        if "brmix" in self.errors:
            # If there is not a valid OUTCAR already, increment
            # error count to 1 to skip first fix
            if self.error_count["brmix"] == 0:
                try:
                    valid_outcar = load_outcar(zpath(os.path.join(directory, "OUTCAR"))).is_stopped is False
                except Exception:
                    valid_outcar = False
                if not valid_outcar:
                    self.error_count["brmix"] += 1

            if self.error_count["brmix"] == 0:
                # Valid OUTCAR - simply rerun the job and increment
                # error count for next time
                actions.append({"dict": "INCAR", "action": {"_set": {"ISTART": 1}}})
                self.error_count["brmix"] += 1

            elif self.error_count["brmix"] == 1 and not _uses_linear_mixing(vi["INCAR"]):
                # Linear mixing, per https://vasp.at/wiki/AMIX_MAG and the VASP forum advice
                # to reduce the charge and spin mixing parameters for BRMIX.
                actions.append({"dict": "INCAR", "action": {"_set": _linear_mixing(vi["INCAR"])}})
                self.error_count["brmix"] += 1

            elif (
                self.error_count["brmix"] in {1, 2, 3}
                and vi["KPOINTS"]
                and vi["KPOINTS"].style == Kpoints.supported_modes.Monkhorst
            ):
                # Gamma-centered, odd mesh; ISYM = 0 is the next step if this fails.
                actions.append({"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}})
                self.error_count["brmix"] += 1

                if vi["KPOINTS"] and vi["KPOINTS"].num_kpts < 1 and all(n % 2 == 0 for n in vi["KPOINTS"].kpts[0]):
                    new_kpts = (tuple(n + 1 for n in vi["KPOINTS"].kpts[0]),)
                    actions.append(
                        {
                            "dict": "KPOINTS",
                            "action": {"_set": {"kpoints": new_kpts}},
                        }
                    )

            elif (
                self.error_count["brmix"] in {1, 2, 3}
                and vi["INCAR"].get("KSPACING")
                and not vi["INCAR"].get("KGAMMA", True)
            ):
                actions.append({"dict": "INCAR", "action": {"_set": {"KGAMMA": True}}})
                self.error_count["brmix"] += 1

            else:
                if vi["INCAR"].get("ISYM", 2) > 0:
                    actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})
                if vi["KPOINTS"] and vi["KPOINTS"].style == Kpoints.supported_modes.Monkhorst:
                    actions.append(
                        {
                            "dict": "KPOINTS",
                            "action": {"_set": {"generation_style": "Gamma"}},
                        }
                    )

                # Based on VASP forum's recommendation, you should delete the
                # CHGCAR (and TAUCAR) and WAVECAR when dealing with this error.
                # A.S.R.: Then why only delete them now?
                if vi["INCAR"].get("ICHARG", 0) < 10:
                    actions += [
                        {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
                        {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
                        {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}},
                    ]
                self.error_count["brmix"] += 1

        if "zpotrf" in self.errors:
            # Usually caused by short bond distances. If on the first step and
            # atoms are too close, the volume is increased, but only if VASP is
            # allowed to change the volume (ISIF = 3, 6 or 7). Otherwise, it was due
            # to a step being too big and POTIM should be decreased. If a static run
            # try turning off symmetry. This also happens if NCORE or NPAR
            # is set to a large value for a small structure.
            incar = vi["INCAR"]
            zpotrf_actions = []

            try:
                oszicar = Oszicar(os.path.join(directory, "OSZICAR"))
                # Oszicar returns [{}] for an empty file, so only count populated steps.
                nsteps = len([step for step in oszicar.ionic_steps if step])
            except Exception:
                nsteps = 0

            if incar.get("ISYM", 2) > 0:
                zpotrf_actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

            # The natoms of 5 was chosen somewhat arbitrarily. Could be worth revisiting to fine-tune.
            if len(vi["POSCAR"].structure) < 5 and (incar.get("NCORE", 1) > 1 or incar.get("NPAR", 1) > 1):
                zpotrf_actions.append({"dict": "INCAR", "action": {"_set": {"NCORE": 1}}})
                if incar.get("NPAR", 1) > 1:
                    zpotrf_actions.append({"dict": "INCAR", "action": {"_unset": {"NPAR": 1}}})
            elif incar.get("NSW", 0) > 0:
                if nsteps == 0:
                    # Only expand the cell if atoms are actually too close. Scale isotropically
                    # so the closest contact reaches the threshold, capping the linear strain.
                    structure = vi["POSCAR"].structure
                    min_ratio = _min_covalent_distance_ratio(structure)
                    if min_ratio is not None and min_ratio < MIN_COVALENT_DISTANCE_RATIO:
                        # The default ISIF (0 for MD, 2 otherwise) and ISIF = 4, 5 keep the volume fixed,
                        # e.g. for slabs. The cell is the user's choice there, so the input is unrecoverable.
                        if incar.get("ISIF", 2) not in {3, 6, 7}:
                            warnings.warn(
                                f"ZPOTRF on the first ionic step with interatomic distances down to {min_ratio:.2f} "
                                "times the sum of covalent radii. The cell is not expanded since ISIF does not "
                                "allow volume changes; check the input structure.",
                                UserWarning,
                            )
                            zpotrf_actions = []
                        else:
                            scale = MIN_COVALENT_DISTANCE_RATIO / max(min_ratio, 1e-8)
                            strain = min(scale - 1, MAX_CLOSE_CONTACT_STRAIN)
                            structure.apply_strain(strain)
                            zpotrf_actions.append(
                                {"dict": "POSCAR", "action": {"_set": {"structure": structure.as_dict()}}}
                            )
                            # VASP recommends deleting CHGCAR/TAUCAR/WAVECAR if incompatible with the structure.
                            if incar.get("ICHARG", 0) < 10:
                                zpotrf_actions += [
                                    {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
                                    {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
                                    {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}},
                                ]
                else:
                    potim = round(incar.get("POTIM", 0.5) / 2.0, 2)
                    zpotrf_actions.append({"dict": "INCAR", "action": {"_set": {"POTIM": potim}}})

            actions.extend(zpotrf_actions)

        if self.errors.intersection(["subspacematrix"]):
            # Sometimes, this error can be due to parallelization issues with running across too many cores
            # on a small structure. If this is the case, try reducing the number of cores or increasing NCORE or NPAR
            if self.error_count["subspacematrix"] == 0 and vi["INCAR"].get("LREAL", False) is not False:
                actions.append({"dict": "INCAR", "action": {"_set": {"LREAL": False}}})
            elif self.error_count["subspacematrix"] == 1 and vi["INCAR"].get("PREC", "Normal") != "Accurate":
                actions.append({"dict": "INCAR", "action": {"_set": {"PREC": "Accurate"}}})
            self.error_count["subspacematrix"] += 1

        if (
            self.errors.intersection(["rspher", "real_optlay", "nicht_konv"])
            and vi["INCAR"].get("LREAL", False) is not False
        ):
            actions.append({"dict": "INCAR", "action": {"_set": {"LREAL": False}}})

        if (
            self.errors.intersection(["tetirr", "incorrect_shift"])
            and vi["KPOINTS"]
            and vi["KPOINTS"].style == Kpoints.supported_modes.Monkhorst
        ):
            actions.append(
                {
                    "dict": "KPOINTS",
                    "action": {"_set": {"generation_style": "Gamma"}},
                }
            )

        if "rot_matrix" in self.errors:
            if vi["KPOINTS"] and vi["KPOINTS"].style == Kpoints.supported_modes.Monkhorst:
                action = {"_set": {"generation_style": "Gamma"}}
                actions.append({"dict": "KPOINTS", "action": action})
            elif vi["INCAR"].get("ISYM", 2) > 0:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if "triple_product" in self.errors:
            # Invert the lattice vectors instead of swapping two of them. Each vector keeps its place, so the
            # k-point subdivisions, selective dynamics flags and IDIPOL still refer to the same direction.
            s = vi["POSCAR"].structure
            trans = SupercellTransformation(((-1, 0, 0), (0, -1, 0), (0, 0, -1)))
            new_s = trans.apply_transformation(s)
            actions.append(
                {
                    "dict": "POSCAR",
                    "action": {"_set": {"structure": new_s.as_dict()}},
                    "transformation": trans.as_dict(),
                }
            )
            # DIPOL is given in direct coordinates (https://vasp.at/wiki/DIPOL), and EFIELD points along a
            # lattice vector, so both change sign with the basis.
            flipped = {}
            if "DIPOL" in vi["INCAR"]:
                flipped["DIPOL"] = [(-x) % 1 for x in vi["INCAR"]["DIPOL"]]
            if "EFIELD" in vi["INCAR"]:
                flipped["EFIELD"] = -vi["INCAR"]["EFIELD"]
            if flipped:
                actions.append({"dict": "INCAR", "action": {"_set": flipped}})
            # The reciprocal lattice vectors change sign too
            if vi["KPOINTS"] is not None and (settings := _invert_kpoints(vi["KPOINTS"])):
                actions.append({"dict": "KPOINTS", "action": {"_set": settings}})

        if "pricel" in self.errors and vi["INCAR"].get("SYMPREC", 1e-5) > 1e-8:
            settings = {"SYMPREC": 1e-8}
            if vi["INCAR"].get("ISYM", 2) > 0:
                settings["ISYM"] = 0
            actions.append({"dict": "INCAR", "action": {"_set": settings}})

        if "coef" in self.errors:
            actions.append({"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}})
            # Meta-GGAs also need the TAUCAR, since restarting them from the CHGCAR alone can lead to
            # EDWAV errors (https://vasp.at/forum/viewtopic.php?p=33191).
            restart_files = ["CHGCAR"]
            if str(vi["INCAR"].get("METAGGA", "None")).lower() != "none":
                restart_files.append("TAUCAR")
            restart_paths = [os.path.join(directory, file) for file in restart_files]
            if vi["INCAR"].get("ICHARG", 0) in {0, 2} and all(
                os.path.isfile(path) and os.path.getsize(path) > 0 for path in restart_paths
            ):
                actions.append({"dict": "INCAR", "action": {"_set": {"ICHARG": 1}}})

        if "brions" in self.errors:
            # Copy CONTCAR to POSCAR so we do not lose our progress.
            if is_valid_poscar("CONTCAR", directory):
                actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})

            # By default, increase POTIM per the VASP error message. But if that does not work,
            # we should try IBRION = 2 since it is less sensitive to POTIM.
            potim = round(vi["INCAR"].get("POTIM", 0.5) + 0.1, 2)
            if self.error_count["brions"] == 1 and vi["INCAR"].get("IBRION", 0) == 1:
                # Reset POTIM to default value and switch to IBRION = 2
                actions.append({"dict": "INCAR", "action": {"_set": {"IBRION": 2, "POTIM": 0.5}}})
            else:
                # Increase POTIM
                actions.append({"dict": "INCAR", "action": {"_set": {"POTIM": potim}}})
            self.error_count["brions"] += 1

        if "zbrent" in self.errors:
            # ZBRENT is caused by numerical noise in the forces, often near the PES minimum
            # This is often a severe problem for systems with many atoms, flexible
            # structures (e.g. zeolites, MOFs), and surfaces with adsorbates present. It is
            # a tricky one to resolve and generally occurs with IBRION = 2, which is otherwise
            # a fairly robust optimization algorithm.
            #
            # VASP recommends moving CONTCAR to POSCAR and tightening EDIFF to improve the forces.
            # That is our first option, along with setting NELMIN to 8 to ensure the forces are
            # high quality. Our backup option if this does not help is to switch to IBRION = 1.
            #
            # If the user has specified vtst_fixes = True, we instead switch right away to FIRE, which is known
            # to be much more robust near the PES minimum. It is not the default because it requires
            # VTST to be installed.

            ediff = vi["INCAR"].get("EDIFF", 1e-4)

            # Copy CONTCAR to POSCAR so we don't lose our progress.
            if is_valid_poscar("CONTCAR", directory):
                actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})

            # Tighten EDIFF per the VASP warning message. We tighten it by a factor of 10 unless
            # it is > 1e-6 (in which case we set it to 1e-6) or 1e-8 in which case we stop tightening
            if ediff > 1e-8:
                if ediff > 1e-6:
                    actions.append({"dict": "INCAR", "action": {"_set": {"EDIFF": 1e-6}}})
                else:
                    actions.append({"dict": "INCAR", "action": {"_set": {"EDIFF": ediff / 10}}})

            # Set NELMIN to 8 to further ensure we have accurate forces. NELMIN of 4 to 8 is also
            # recommended if IBRION = 1 is set anyway.
            if vi["INCAR"].get("NELMIN", 2) < 8:
                actions.append({"dict": "INCAR", "action": {"_set": {"NELMIN": 8}}})

            # FIRE almost always resolves this issue but requires VTST to be installed. We provide
            # it as a non-default option for the user. It is also not very sensitive to POTIM, unlike
            # IBRION = 1. FIRE requires accurate forces but is unlikely to run into the zbrent issue.
            # Since accurate forces are required for FIRE, we also need EDIFF to be tight and NELMIN
            # to be set, e.g. to 8. This was already done above.
            if vi["INCAR"].get("IBRION") in {40, 44}:
                # IRC and improved dimer runs are not minimizations, so their IBRION is kept.
                pass
            elif self.vtst_fixes:
                if vi["INCAR"].get("IOPT", 0) != 7:
                    actions.append({"dict": "INCAR", "action": {"_set": {"IOPT": 7, "IBRION": 3, "POTIM": 0}}})
            else:
                # By default, we change IBRION to 1 if the first CONTCAR to POSCAR swap did not work.
                # We do not do this right away because IBRION = 1 is very sensitive to POTIM, which may
                # cause a brions error downstream. We want to avoid the loop condition of zbrent -->
                # switch to IBRION = 1 --> brions --> increase POTIM --> brions --> switch back to IBRION = 2
                # --> zbrent --> and so on. The best way to avoid this is trying to get it to converge in the
                # first place without switching IBRION to 1.
                if self.error_count["zbrent"] == 1:
                    actions.append({"dict": "INCAR", "action": {"_set": {"IBRION": 1}}})

            self.error_count["zbrent"] += 1

        if "too_few_bands" in self.errors and (
            nbands := vi["INCAR"].get("NBANDS") or self._get_nbands_from_outcar(directory)
        ):
            new_nbands = max(int(1.1 * nbands), nbands + 1)  # This handles the case when nbands is too low (< 8).
            actions.append({"dict": "INCAR", "action": {"_set": {"NBANDS": new_nbands}}})

        if self.errors & {"pssyevx", "pdsyevx"} and _get_algo(vi["INCAR"]) != "normal":
            actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})

        if "eddrmm" in self.errors:
            # RMM algorithm is not stable for this calculation
            # Copy CONTCAR to POSCAR if CONTCAR has already been populated.
            if is_valid_poscar("CONTCAR", directory):
                actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
            if _get_algo(vi["INCAR"]) in {"fast", "veryfast"}:
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})
            else:
                current_potim = vi["INCAR"].get("POTIM", 0.5)
                if (potim := round(current_potim / 2.0, 2)) < current_potim:
                    actions.append({"dict": "INCAR", "action": {"_set": {"POTIM": potim}}})

            if vi["INCAR"].get("ICHARG", 0) < 10:
                actions += [
                    {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
                    {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
                    {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}},
                ]
            self.error_count["eddrmm"] += 1

        if "edddav" in self.errors:
            # Copy CONTCAR to POSCAR if CONTCAR has already been populated.
            if is_valid_poscar("CONTCAR", directory):
                actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
            if vi["INCAR"].get("ICHARG", 0) < 10:
                actions += [
                    {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
                    {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
                ]

            # This sometimes comes up with ALGO = Fast. We will switch the ALGO.
            # ALGO = All fails with tetrahedron smearing (ISMEAR < 0) and is unusable with
            # potential-only functionals, so fall back to Normal there.
            if _is_potential_only(vi["INCAR"]) or (
                _get_algo(vi["INCAR"]) != "all" and vi["INCAR"].get("ISMEAR", 1) < 0
            ):
                if _get_algo(vi["INCAR"]) != "normal":
                    actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})
            elif _get_algo(vi["INCAR"]) != "all":
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})

            # This can sometimes be due to load-balancing issues for small systems.
            # See bottom of https://www.vasp.at/wiki/index.php/NCORE. A.S.R. ran some
            # tests and found: 1) Changing LPLANE and NSIM does not help. 2) The suggestion
            # of NCORE = # cores is not robust for KNL (too high). 3) Setting NPAR = sqrt(# cores)
            # does not always resolve the issue. The best solution, aside from requesting fewer
            # resources, seems to be to just increase NCORE slightly. That's what I do here.
            nprocs = multiprocessing.cpu_count()
            try:
                nelect = load_outcar(os.path.join(directory, "OUTCAR")).nelect
            except Exception:
                nelect = 1  # dummy value
            if nelect < nprocs:
                actions.append({"dict": "INCAR", "action": {"_set": {"NCORE": vi["INCAR"].get("NCORE", 1) * 2}}})
                if "NPAR" in vi["INCAR"]:
                    actions.append({"dict": "INCAR", "action": {"_unset": {"NPAR": 1}}})

        if "grad_not_orth" in self.errors:
            actions.extend(_correct_grad_not_orth(vi["INCAR"], self.errors, self.error_count, directory))

        if self.errors & {"zheev", "eddiag"}:
            # Escalate VeryFast/Fast -> Normal -> All. ALGO = Exact is avoided since it is expensive
            # and memory-heavy, and ALGO = All is skipped for ISMEAR < 0 since it triggers algo_tet.
            # If ALGO cannot be changed, no actions are returned so the error is unrecoverable.
            algo = _get_algo(vi["INCAR"])
            algo_action = None
            if algo in {"veryfast", "fast"}:
                algo_action = {"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}
            elif algo == "normal" and vi["INCAR"].get("ISMEAR", 1) >= 0 and not _is_potential_only(vi["INCAR"]):
                algo_action = {"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}}
            if algo_action:
                # Copy CONTCAR to POSCAR if CONTCAR has already been populated.
                if is_valid_poscar("CONTCAR", directory):
                    actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
                actions.append(algo_action)

        if "elf_kpar" in self.errors and vi["INCAR"].get("KPAR", 1) != 1:
            actions.append({"dict": "INCAR", "action": {"_set": {"KPAR": 1}}})

        if "rhosyg" in self.errors:
            if vi["INCAR"].get("SYMPREC", 1e-5) < 1e-4:
                actions.append({"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-4}}})
            elif vi["INCAR"].get("ISYM", 2) > 0:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if symprec_errors := self.errors & {"posmap", "pricelv"}:
            # VASP advises to decrease or increase SYMPREC by an order of magnitude
            # the default SYMPREC value is 1e-5
            # For PRICELV, see https://www.vasp.at/forum/viewtopic.php?p=25608
            if all(self.error_count[key] == 0 for key in symprec_errors):
                # first, reduce by 10x
                orig_symprec = vi["INCAR"].get("SYMPREC", 1e-5)
                actions.append({"dict": "INCAR", "action": {"_set": {"SYMPREC": float(f"{orig_symprec / 10:.1e}")}}})
            elif all(self.error_count[key] <= 1 for key in symprec_errors):
                # next, increase by 100x (10x the original)
                orig_symprec = vi["INCAR"].get("SYMPREC", 1e-6)
                actions.append({"dict": "INCAR", "action": {"_set": {"SYMPREC": float(f"{orig_symprec * 100:.1e}")}}})
            elif any(self.error_count[key] > 1 for key in symprec_errors) and vi["INCAR"].get("ISYM", 2) > 0:
                # Failing that, disable symmetry altogether
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

            for key in symprec_errors:
                self.error_count[key] += 1

        if "point_group" in self.errors and vi["INCAR"].get("ISYM", 2) > 0:
            actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        # Same correction as StdErrHandler: VASP may print this error to either stream.
        if "kpoints_trans" in self.errors and vi["INCAR"].get("ISYM", 2) > 0:
            actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if "symprec_noise" in self.errors and vi["INCAR"].get("ISYM", 2) > 0:
            if vi["INCAR"].get("SYMPREC", 1e-5) > 1e-6:
                actions.append({"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-6}}})
            else:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if "dfpt_ncore" in self.errors:
            # note that when using "_unset" action, the value is ignored
            if "NCORE" in vi["INCAR"]:
                actions.append({"dict": "INCAR", "action": {"_unset": {"NCORE": 0}}})
            if "NPAR" in vi["INCAR"]:
                actions.append({"dict": "INCAR", "action": {"_unset": {"NPAR": 0}}})

        if self.errors.intersection(["bravais", "ksymm"]):
            # For bravais: VASP recommends refining the lattice parameters
            # or changing SYMPREC (default = 1e-5). See
            # https://www.vasp.at/forum/viewtopic.php?f=3&t=19109
            # Following VASP's advice, we first reduce SYMPREC to 1e-6. If that
            # fails, we turn off symmetry.
            # For ksymm, there's not much information about the issue other than the
            # direct and reciprocal meshes being incompatible.
            # This is basically the same as bravais
            vasp_recommended_symprec = 1e-6
            if (symprec := vi["INCAR"].get("SYMPREC", 1e-5)) > vasp_recommended_symprec:
                actions.append(
                    {"dict": "INCAR", "action": {"_set": {"SYMPREC": min(symprec / 10.0, vasp_recommended_symprec)}}}
                )
            elif vi["INCAR"].get("ISYM", 2) > 0:  # Default ISYM is variable, but always > 0
                actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if "nbands_not_sufficient" in self.errors:
            outcar = load_outcar(os.path.join(directory, "OUTCAR"))
            nbands = self._default_nbands(vi["INCAR"], outcar.nelect, len(vi["POSCAR"].structure))
            # Never lower an NBANDS the user set or VASP actually used.
            used_nbands = self._get_nbands_from_outcar(directory) or 0
            nbands = max(nbands, vi["INCAR"].get("NBANDS") or 0, used_nbands)
            ncore = vi["INCAR"].get("NCORE", 1)
            default_nbands_adjusted = ceil(nbands / ncore) * ncore
            # Rerunning with the NBANDS that just failed would not help, so only act if it increases.
            if default_nbands_adjusted > used_nbands:
                actions.append({"dict": "INCAR", "action": {"_set": {"NBANDS": default_nbands_adjusted}}})

        if "set_core_wf" in self.errors:
            # Unfixable error where the solution is to update the POTCARs
            warnings.warn(
                "We suggest using a new version of the POTCAR files to resolve the SET_CORE_WF error.", UserWarning
            )
            return {"errors": ["set_core_wf"], "actions": None}

        if "read_error" in self.errors:
            # Unfixable error --- the user made a mistake in the INCAR
            warnings.warn("Looks like you made a typo in the INCAR. Please double-check it.", UserWarning)
            return {"errors": ["read_error"], "actions": None}

        if "spin_polarized_harris" in self.errors:
            # Unfixable error --- the user made a mistake in the INCAR
            warnings.warn(
                "You cannot run a calculation with ICHARG >= 10, ISPIN = 2, and NSW > 0. Try setting NSW = 0.",
                UserWarning,
            )
            return {"errors": ["spin_polarized_harris"], "actions": None}

        if "hnform" in self.errors and vi["INCAR"].get("ISYM", 2) > 0:
            # The only solution is to change your k-point grid or disable symmetry
            # For internal calculation compatibility's sake, we do the latter
            actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})

        if "algo_tet" in self.errors:
            # NOTE: This is the algo_tet handler response.
            algo = _get_algo(vi["INCAR"])
            # ALGO=All/Damped / IALGO=5X often fails with ISMEAR < 0. There are two options VASP
            # suggests: 1) Use ISMEAR = 0 (and a small sigma) to get the SCF to converge.
            # 2) Use ALGO = Damped but only *after* an ISMEAR = 0 run where the wavefunction
            # has been stored and read in for the subsequent run.
            if (
                (algo in {"all", "damped"} or (50 <= vi["INCAR"].get("IALGO", 38) <= 59))
                and vi["INCAR"].get("ISMEAR", 1) < 0
                and self.error_count["algo_tet"] == 0
            ):
                # first recovery attempt is to set ALGO to fast (normal for meta-GGAs and hybrids,
                # consistent with the grad_not_orth fix that often accompanies this error). Could fail
                # again in which case we end up here again if some other handler switches algo back to
                # all/damped. This time try the recovery below.
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": _fallback_algo(vi["INCAR"])}}})
            #
            # We will only hit the 2nd algo_tet error if the ALGO was changed back from Fast to All/Damped
            # by e.g. NonConvergingErrorHandler
            # NOTE this relies on self.errors being reset on empty set on every .check call
            if self.error_count["algo_tet"] > 0:
                actions.append({"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}})
                if vi["INCAR"].get("NEDOS") or vi["INCAR"].get("EMIN") or vi["INCAR"].get("EMAX"):
                    warnings.warn(
                        "This looks like a DOS run. You may want to follow-up this job with ALGO = Damped"
                        " and ISMEAR = -5, using the wavefunction from the current job.",
                        UserWarning,
                    )
            self.error_count["algo_tet"] += 1

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": list(self.errors), "actions": actions}

    @staticmethod
    def _default_nbands(incar: Incar, nelect: float, nions: int) -> int:
        """Return the default NBANDS that VASP would use.

        The base formula is from https://www.vasp.at/wiki/index.php/NBANDS. The wiki only says that the
        spin-polarised default is increased for the initial magnetic moments; the floor((sum(MAGMOM) + 1) / 2)
        term follows VASP's main.F (as in pymatgen's VaspInputSet.estimate_nbands). Noncollinear runs
        (LNONCOLLINEAR or LSORBIT) double the default.
        """
        nbands = max(int(nelect + 2.5) // 2 + max(nions // 2, 3), int(0.6 * nelect))  # int(x + 0.5) is NINT
        noncollinear = incar.get("LNONCOLLINEAR", False) or incar.get("LSORBIT", False)
        if incar.get("ISPIN", 1) == 2 and not noncollinear:
            magmom = incar.get("MAGMOM", [1.0] * nions)  # VASP default is 1 muB per ion
            try:
                total_mag = sum(float(m) for m in magmom)
            except (TypeError, ValueError):
                total_mag = 0.0
            if np.isfinite(total_mag):
                nbands += max(int((total_mag + 1) // 2), 0)
        if noncollinear:
            nbands *= 2
        return nbands

    @staticmethod
    def _get_nbands_from_outcar(directory: str) -> int | None:
        nbands = None
        if os.path.isfile(outcar_path := os.path.join(directory, "OUTCAR")):
            with open(outcar_path) as file:
                for line in file:
                    # Have to take the last NBANDS line since sometimes VASP
                    # updates it automatically even if the user specifies it.
                    # The last one is marked by NBANDS= (no space).
                    if "NBANDS=" in line:
                        try:
                            d = line.split("=")
                            nbands = int(d[-1].strip())
                            break
                        except (IndexError, ValueError):
                            pass
        return nbands


def _has_partial_occupancies(outcar: Outcar) -> bool:
    """Whether the OUTCAR lists any partially occupied band, i.e. the system is treated as a metal."""
    tables = outcar.read_table_pattern(
        header_pattern=r"band No\.\s+band energies\s+occupation",
        row_pattern=r"\d+\s+-?\d+\.\d+\s+(-?\d+\.\d+)",
        footer_pattern=r"",
        last_one_only=False,
    )
    # Filled bands are printed as 2 without spin polarization and as 1 otherwise.
    full = 1 if outcar.spin or outcar.noncollinear else 2
    return any(0.01 < float(row[0]) / full < 0.99 for table in tables for row in table)


class LrfCommutatorHandler(ErrorHandler):
    """
    Corrects LRF_COMMUTATOR errors by setting LPEAD=True if not already set.
    LPEAD is not supported for metals (https://vasp.at/wiki/LPEAD), so nothing
    is changed if the OUTCAR shows partially occupied bands.
    Note that switching LPEAD=T can slightly change results versus the
    default due to numerical evaluation of derivatives.
    """

    is_monitor = True

    error_msgs: ClassVar = {"lrf_comm": ["LRF_COMMUTATOR internal error"]}

    def __init__(self, output_filename: str = "std_err.txt") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the file where the stderr for vasp
                is being redirected. The error messages that are checked are
                present in the stderr. Defaults to "std_err.txt", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
        """
        self.output_filename = output_filename
        self.errors: set[str] = set()
        self.error_count: Counter = Counter()

    def check(self, directory="./"):
        """Check for error."""
        self.errors = set()
        with open(os.path.join(directory, self.output_filename)) as file:
            for line in file:
                line = line.strip()
                for err, msgs in LrfCommutatorHandler.error_msgs.items():
                    for msg in msgs:
                        if line.find(msg) != -1:
                            self.errors.add(err)
        return len(self.errors) > 0

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        actions = []
        vi = VaspInput.from_directory(directory)

        outcar = load_outcar(zpath(os.path.join(directory, "OUTCAR")))
        if "lrf_comm" in self.errors and outcar.is_stopped is False and not vi["INCAR"].get("LPEAD"):
            if _has_partial_occupancies(outcar):
                warnings.warn(
                    "LRF_COMMUTATOR error in a system with partial occupancies. LPEAD = .TRUE. is not "
                    "supported for metals (https://vasp.at/wiki/LPEAD), so it was not set.",
                    UserWarning,
                )
            else:
                actions.append({"dict": "INCAR", "action": {"_set": {"LPEAD": True}}})

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": list(self.errors), "actions": actions}


class StdErrHandler(ErrorHandler):
    """
    Master StdErr class that handles a number of common errors
    that occur during VASP runs with error messages only in
    the standard error.
    """

    is_monitor = True

    error_msgs: ClassVar = {
        "kpoints_trans": VaspErrorHandler.error_msgs["kpoints_trans"],
        "out_of_memory": ["Allocation would exceed memory limit"],
        "grad_not_orth": VaspErrorHandler.error_msgs["grad_not_orth"],
    }

    def __init__(self, output_filename: str = "std_err.txt") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the file where the stderr for vasp
                is being redirected. The error messages that are checked are
                present in the stderr. Defaults to "std_err.txt", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
        """
        self.output_filename = output_filename
        self.errors: set[str] = set()
        self.error_count: Counter = Counter()

    def check(self, directory="./"):
        """Check for error."""
        self.errors = set()
        with open(os.path.join(directory, self.output_filename)) as file:
            for line in file:
                line = line.strip()
                for err, msgs in StdErrHandler.error_msgs.items():
                    for msg in msgs:
                        if line.find(msg) != -1:
                            self.errors.add(err)
        return len(self.errors) > 0

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        actions = []
        vi = VaspInput.from_directory(directory)

        # Per the VASP wiki (Number_of_G-vectors_changed_in_the_star), the k-mesh is not the cause.
        # Of the advised fixes, only switching off symmetry leaves the user's ENCUT and k-points intact.
        if "kpoints_trans" in self.errors and vi["INCAR"].get("ISYM", 2) > 0:
            actions.append({"dict": "INCAR", "action": {"_set": {"ISYM": 0}}})
            self.error_count["kpoints_trans"] += 1

        if "out_of_memory" in self.errors and vi["INCAR"].get("KPAR", 1) > 1:
            reduced_kpar = max(vi["INCAR"].get("KPAR", 1) // 2, 1)
            actions.append({"dict": "INCAR", "action": {"_set": {"KPAR": reduced_kpar}}})

        if "grad_not_orth" in self.errors:
            actions.extend(_correct_grad_not_orth(vi["INCAR"], self.errors, self.error_count, directory))

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": list(self.errors), "actions": actions}


class AliasingErrorHandler(ErrorHandler):
    """
    Master VaspErrorHandler class that handles a number of common errors
    that occur during VASP runs.
    """

    is_monitor = True

    error_msgs: ClassVar = {
        "aliasing": ["WARNING: small aliasing (wrap around) errors must be expected"],
        "aliasing_incar": ["Your FFT grids (NGX,NGY,NGZ) are not sufficient for an accurate"],
    }

    def __init__(self, output_filename: str = "vasp.out") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the file where the stdout for vasp
                is being redirected. The error messages that are checked are
                present in the stdout. Defaults to "vasp.out", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
        """
        self.output_filename = output_filename
        self.errors: set[str] = set()

    def check(self, directory="./"):
        """Check for error."""
        incar = Incar.from_file(os.path.join(directory, "INCAR"))
        self.errors = set()
        with open(os.path.join(directory, self.output_filename)) as file:
            for line in file:
                line = line.strip()
                for err, msgs in AliasingErrorHandler.error_msgs.items():
                    for msg in msgs:
                        if line.find(msg) != -1:
                            # this checks if we want to run a charged
                            # computation (e.g., defects) if yes we don't
                            # want to kill it because there is a change in e-
                            # density (brmix error)
                            if err == "brmix" and "NELECT" in incar:
                                continue
                            self.errors.add(err)
        return len(self.errors) > 0

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        actions = []
        vi = VaspInput.from_directory(directory)

        if "aliasing" in self.errors:
            with open(os.path.join(directory, "OUTCAR")) as file:
                grid_adjusted = False
                changes_dict = {}
                r = re.compile(r".+aliasing errors.*(NG.)\s*to\s*(\d+)")
                for line in file:
                    m = r.match(line)
                    if m:
                        changes_dict[m.group(1)] = int(m.group(2))
                        grid_adjusted = True
                    # Ensure that all NGX, NGY, NGZ have been checked
                    if grid_adjusted and "NGZ" in line:
                        actions.append({"dict": "INCAR", "action": {"_set": changes_dict}})
                        if vi["INCAR"].get("ICHARG", 0) < 10:
                            delete_chgcar = {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}}
                            delete_taucar = {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}}
                            delete_wavecar = {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}}
                            actions += [delete_chgcar, delete_taucar, delete_wavecar]
                        break

        if "aliasing_incar" in self.errors:
            # vasp seems to give different warnings depending on whether the
            # aliasing error was caused by user supplied inputs
            dct = {k: 1 for k in ("NGX", "NGY", "NGZ") if k in vi["INCAR"]}
            actions.append({"dict": "INCAR", "action": {"_unset": dct}})

            if vi["INCAR"].get("ICHARG", 0) < 10:
                actions += [
                    {
                        "file": "CHGCAR",
                        "action": {"_file_delete": {"mode": "actual"}},
                    },
                    {
                        "file": "TAUCAR",
                        "action": {"_file_delete": {"mode": "actual"}},
                    },
                    {
                        "file": "WAVECAR",
                        "action": {"_file_delete": {"mode": "actual"}},
                    },
                ]

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": list(self.errors), "actions": actions}


class DriftErrorHandler(ErrorHandler):
    """Corrects for total drift exceeding the force convergence criteria.

    Drift is reduced by setting PREC = Accurate, which gives more accurate forces. If PREC is
    already Accurate, the error is unrecoverable. PREC = High with ENAUG is not used, since
    PREC = High is deprecated and ENAUG only has an effect with the deprecated PREC settings.
    ADDGRID and ENCUT are never changed: VASP advises against setting ADDGRID by default, and
    ENCUT is the user's choice of basis.
    """

    def __init__(self, max_drift=None, to_average=3, enaug_multiply=2) -> None:
        """Initialize the handler with max drift.

        Args:
            max_drift (float): Max allowed drift in eV/Å. Leaving this at the default of None uses
                -EDIFFG from the INCAR of the job being checked.
            to_average (int): Number of most recent ionic steps over which the drift is averaged.
            enaug_multiply (float): Deprecated and unused. Kept only so that serialized handlers
                can still be loaded.
        """
        self.max_drift = max_drift
        self.to_average = int(to_average)
        self.enaug_multiply = enaug_multiply
        if enaug_multiply != 2:
            warnings.warn(
                "enaug_multiply is deprecated and has no effect; DriftErrorHandler no longer adjusts ENAUG.",
                DeprecationWarning,
                stacklevel=2,
            )
        # Effective max drift for the current job, recomputed on every check
        self.curr_max_drift = max_drift

    def _get_curr_drift(self, outcar) -> float:
        drifts = outcar.data.get("drift", [])[::-1][: self.to_average]
        return np.average([np.linalg.norm(dct) for dct in drifts])

    def check(self, directory="./"):
        """Check for error."""
        incar = Incar.from_file(os.path.join(directory, "INCAR"))
        if incar.get("EDIFFG", 0.1) >= 0 or incar.get("NSW", 0) <= 1:
            # Only activate when force relaxing and ionic steps
            # NSW check prevents accidental effects when running DFPT
            return False

        self.curr_max_drift = self.max_drift or -incar["EDIFFG"]

        try:
            outcar = load_outcar(os.path.join(directory, "OUTCAR"))
        except Exception:
            # Can't perform check if Outcar not valid
            return False

        if len(outcar.data.get("drift", [])) < self.to_average:
            # Ensure enough steps to get average drift
            return False

        return self._get_curr_drift(outcar) > self.curr_max_drift

    def correct(self, directory="./"):
        """Perform corrections."""
        vi = VaspInput.from_directory(directory)
        outcar = load_outcar(os.path.join(directory, "OUTCAR"))
        errors = [f"Excessive drift {self._get_curr_drift(outcar)} > {self.curr_max_drift}"]

        # PREC = Accurate is the only correction, so there is nothing left to try once it is set.
        if str(vi["INCAR"].get("PREC", "Normal")).lower() == "accurate":
            return {"errors": errors, "actions": None}

        backup(VASP_BACKUP_FILES, directory=directory)
        actions = []
        # Move CONTCAR to POSCAR if valid
        if is_valid_poscar("CONTCAR", directory):
            actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
        # Denser FFT grid reduces egg-box effects and noise in the forces
        actions.append({"dict": "INCAR", "action": {"_set": {"PREC": "Accurate"}}})

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": errors, "actions": actions}


class MeshSymmetryErrorHandler(ErrorHandler):
    """
    Corrects the mesh symmetry error in VASP. This error is sometimes
    non-fatal. So this error handler only checks at the end of the run,
    and if the run has converged, no error is recorded.
    """

    is_monitor = False

    def __init__(self, output_filename: str = "vasp.out", output_vasprun="vasprun.xml") -> None:
        """Initialize the handler with the output files to check.

        Args:
            output_filename (str): This is the file where the stdout for vasp
                is being redirected. The error messages that are checked are
                present in the stdout. Defaults to "vasp.out", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
            output_vasprun (str): Filename for the vasprun.xml file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename
        self.output_vasprun = output_vasprun

    def check(self, directory="./") -> bool:
        """Check for error."""
        msg = "Reciprocal lattice and k-lattice belong to different class of lattices."

        vi = VaspInput.from_directory(directory)
        # disregard this error if KSPACING is set and no KPOINTS file is generated
        if vi["INCAR"].get("KSPACING", False):
            return False

        # According to VASP admins, you can disregard this error
        # if symmetry is off (i.e. ISYM = -1 or 0)
        # Also disregard if automatic KPOINT generation is used
        if vi["INCAR"].get("ISYM", 2) <= 0 or (
            vi["KPOINTS"] and vi["KPOINTS"].style == Kpoints.supported_modes.Automatic
        ):
            return False

        try:
            v = load_vasprun(os.path.join(directory, self.output_vasprun))
            if v.converged:
                return False
        except Exception:
            pass
        with open(os.path.join(directory, self.output_filename)) as file:
            for line in file:
                line = line.strip()
                if line.find(msg) != -1:
                    return True
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        vi = VaspInput.from_directory(directory)
        kpoints = vi.get("KPOINTS")
        # A Gamma-centred mesh with the same subdivisions preserves the lattice symmetry
        # (only Gamma-centred meshes are safe for hexagonal and fcc cells). Failing that,
        # switch off symmetry.
        if kpoints is not None and kpoints.style == Kpoints.supported_modes.Monkhorst:
            actions = [{"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}}]
        elif vi["INCAR"].get("ISYM", 2) > 0:
            actions = [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
        else:
            return {"errors": ["mesh_symmetry"], "actions": None}
        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["mesh_symmetry"], "actions": actions}


class UnconvergedErrorHandler(ErrorHandler):
    """Check if a run is converged."""

    is_monitor = False

    def __init__(self, output_filename: str = "vasprun.xml") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): Filename for the vasprun.xml file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        try:
            v = load_vasprun(os.path.join(directory, self.output_filename))
            if not v.converged:
                return True
        except Exception:
            pass
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        v = load_vasprun(os.path.join(directory, self.output_filename))
        algo = _get_algo(v.incar)
        actions = []
        errors = ["Unconverged"]
        if not v.converged_electronic:
            # NOTE: This is the amin error handler
            # Sometimes an AMIN warning can appear with large unit cell dimensions, so we'll address it now
            if max(v.final_structure.lattice.abc) > 50.0 and v.incar.get("AMIN", 0.1) > 0.01:
                actions.append({"dict": "INCAR", "action": {"_set": {"AMIN": 0.01}}})

            if (
                v.incar.get("ISMEAR", 1) >= 0
                and v.incar.get("METAGGA", "--") != "--"
                and algo != "all"
                and not 50 <= v.incar.get("IALGO", 38) <= 59
                and not _is_potential_only(v.incar)
            ):
                # If meta-GGA, go straight to Algo = All only if ISMEAR is greater or equal 0.
                # Algo = All is recommended in the VASP manual and some meta-GGAs explicitly
                # say to set Algo = All for proper convergence. I am using "--" as the check
                # for METAGGA here because this is the default in the vasprun.xml file
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})

            # If a hybrid is used, do not set Algo = Fast or VeryFast. Hybrid calculations do not
            # support these algorithms, but no warning is printed.
            # The ladder is All -> Damped. If ALGO is already Damped, fall through to the mixing settings below.
            if v.incar.get("LHFCALC", False):
                # ALGO = All/Damped fail with tetrahedron smearing (ISMEAR < 0; the default is 1).
                if v.incar.get("ISMEAR", 1) >= 0:
                    if algo not in {"all", "damped"}:
                        actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})
                    # See the VASP manual section on LHFCALC for more information.
                    elif algo == "all":
                        actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Damped", "TIME": 0.5}}})
                elif algo != "normal" or ("ALGO" not in v.incar and 50 <= v.incar.get("IALGO", 38) <= 59):
                    actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})

            # Ladder from VeryFast to Fast to Normal to All
            # (except for meta-GGAs and hybrids).
            # These progressively switch to more stable but more
            # expensive algorithms.
            if len(actions) == 0:
                if algo == "veryfast":
                    actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Fast"}}})
                elif algo == "fast":
                    actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})
                elif algo == "normal" and v.incar.get("ISMEAR", 1) >= 0 and not _is_potential_only(v.incar):
                    # NB: default for ISMEAR is 1. To avoid algo_tet errors, only set
                    # ALGO = ALL if ISMEAR >= 0
                    actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})
                else:
                    # Try linear mixing (https://vasp.at/wiki/AMIX_MAG) as last resort. No NELMDL:
                    # its default is 0 when a WAVECAR is read (https://vasp.at/wiki/NELMDL).
                    new_settings = {"ISTART": 1, "ALGO": "Normal", **_linear_mixing(v.incar, halve=False)}

                    if not all(v.incar.get(k, "") == val for k, val in new_settings.items()):
                        actions.append({"dict": "INCAR", "action": {"_set": new_settings}})

        elif not v.converged_ionic:
            # Just continue optimizing with RMM-DIIS, which is efficient close to a minimum
            # (https://vasp.at/wiki/Structure_optimization), and let other handlers fix ionic optimizer
            # parameters. MD (IBRION = 0), IRC (40) and improved dimer (44) runs are not turned into a
            # minimization, and a VTST optimizer (nonzero IOPT) keeps the IBRION = 3 it runs with.
            vi = VaspInput.from_directory(directory)
            # IBRION defaults to -1 for NSW = -1 or 0, and to 0 otherwise (https://vasp.at/wiki/IBRION).
            ibrion = vi["INCAR"].get("IBRION", -1 if vi["INCAR"].get("NSW", 0) in (-1, 0) else 0)
            if ibrion not in {0, 40, 44} and not vi["INCAR"].get("IOPT"):
                actions.append({"dict": "INCAR", "action": {"_set": {"IBRION": 1}}})
            # An IRC run has to start at the transition state (https://vasp.at/wiki/IRC_calculations),
            # so it is not continued from a point further along the path.
            if ibrion != 40 and is_valid_poscar("CONTCAR", directory):
                actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})

        if actions:
            vi = VaspInput.from_directory(directory)

            # Check for PSMAXN errors - see extensive discussion here
            # https://github.com/materialsproject/custodian/issues/133
            # Only correct PSMAXN when run didn't converge for fixable reasons
            if os.path.isfile(os.path.join(directory, "OUTCAR")):
                with open(os.path.join(directory, "OUTCAR")) as file:
                    outcar_as_str = file.read()
                if "PSMAXN for non-local potential too small" in outcar_as_str:
                    if vi["INCAR"].get("LREAL", False) not in (False, "False", "false"):
                        actions += [
                            {"dict": "INCAR", "action": {"_set": {"LREAL": False}}},
                        ]
                    errors += ["psmaxn"]

            backup(VASP_BACKUP_FILES, directory=directory)
            VaspModder(vi=vi, directory=directory).apply_actions(actions)
            return {"errors": errors, "actions": actions}

        # Unfixable error. Just return None for actions.
        return {"errors": errors, "actions": None}


class IncorrectSmearingHandler(ErrorHandler):
    """
    Check if a calculation is a metal (zero bandgap), has been run with
    ISMEAR=-5, and is not a static calculation, which is only appropriate for
    semiconductors. If this occurs, this handler will rerun the calculation
    using the smearing settings appropriate for metals (ISMEAR=2, SIGMA=0.2).
    """

    is_monitor = False

    def __init__(self, output_filename: str = "vasprun.xml") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): Filename for the vasprun.xml file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        try:
            v = load_vasprun(os.path.join(directory, self.output_filename))
            # check whether bandgap is zero, tetrahedron smearing was used
            # and relaxation is performed.
            if v.eigenvalue_band_properties[0] == 0 and v.incar.get("ISMEAR", 1) < -3 and v.incar.get("NSW", 0) > 1:
                return True
        except Exception:
            pass
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        vi = VaspInput.from_directory(directory)

        actions = [
            {"dict": "INCAR", "action": {"_set": {"ISMEAR": 2}}},
            {"dict": "INCAR", "action": {"_set": {"SIGMA": 0.2}}},
        ]

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["IncorrectSmearing"], "actions": actions}


class KspacingMetalHandler(ErrorHandler):
    """
    Check if a SCAN calculation is a metal (zero bandgap) but has been run with
    a KSPACING value appropriate for semiconductors. If this occurs, this handler
    will rerun the calculation using the KSPACING setting appropriate for metals
    (KSPACING=0.22). Note that this handler depends on values set by set_kspacing
    logic in MPScanRelaxSet.
    """

    is_monitor = False

    def __init__(self, output_filename: str = "vasprun.xml") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): Filename for the vasprun.xml file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        try:
            v = load_vasprun(os.path.join(directory, self.output_filename))
            # check whether bandgap is zero and KSPACING is too large
            # using 0 as fallback value for KSPACING so that this handler does not trigger if KSPACING is not set
            if v.eigenvalue_band_properties[0] == 0 and v.incar.get("KSPACING", 0) > 0.22:
                return True
        except Exception:
            pass
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        vi = VaspInput.from_directory(directory)

        _dummy_structure = Structure(
            [1, 0, 0, 0, 1, 0, 0, 0, 1],
            ["I"],
            [[0, 0, 0]],
        )
        new_vis = MPScanRelaxSet(_dummy_structure, bandgap=0)

        actions = []
        actions.append({"dict": "INCAR", "action": {"_set": {"KSPACING": new_vis.incar["KSPACING"]}}})

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["ScanMetal"], "actions": actions}


class LargeSigmaHandler(ErrorHandler):
    """
    When ISMEAR >= 0 (Methfessel-Paxton order ISMEAR; order-0 is equivalent to Gaussian smearing),
    monitor the magnitude of the entropy term `eentropy` in the vasprun.xml ionic steps.
    If the entropy term is larger than 1 meV/atom, reduce the
    value of SIGMA. See VASP documentation for ISMEAR.
    """

    is_monitor: bool = True

    def __init__(self, e_entropy_tol: float = 1e-3, min_sigma: float = 0.001, output_filename: str = "OUTCAR") -> None:
        """Initializes the handler with a buffer time."""
        self.e_entropy_tol = e_entropy_tol
        self.min_sigma = min_sigma
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        incar = Incar.from_file(os.path.join(directory, "INCAR"))
        if incar.get("ISMEAR", 1) < 0:
            # skip check
            return False

        try:
            outcar = load_outcar(os.path.join(directory, self.output_filename))

            # get entropy terms, ionic step counts, and number of completed ionic steps
            outcar.read_pattern(
                {"smearing_entropy": r"entropy T\*S.*= *(\D\d*\.\d*)"},
                postprocess=float,
                reverse=False,
                terminate_on_match=False,
            )
            outcar.read_pattern(
                {"electronic_step_indices": r"Iteration\s*\d+\s*\(\s*(\d+)\s*\)"},
                postprocess=int,
                reverse=False,
                terminate_on_match=False,
            )
            outcar.read_pattern({"completed_ionic_steps": r"(aborting loop)"}, reverse=False, terminate_on_match=False)

            completed_ionic_steps = len(outcar.data.get("completed_ionic_steps"))
            entropies_per_atom = [0.0 for _ in range(completed_ionic_steps)]

            electronic_step_indices = [step[0] for step in outcar.data.get("electronic_step_indices", [])]
            smearing_entropy = outcar.data.get("smearing_entropy", [0.0 for _ in electronic_step_indices])

            ionic_step_idx = 0
            for electronic_step_idx, entropy in zip(electronic_step_indices, smearing_entropy, strict=False):
                if electronic_step_idx == 1:
                    ionic_step_idx += 1
                if ionic_step_idx <= completed_ionic_steps:
                    entropies_per_atom[ionic_step_idx - 1] = entropy

            if len(entropies_per_atom) > 0:
                n_atoms = len(Structure.from_file(os.path.join(directory, "POSCAR")))
                self.entropy_per_atom = np.max(np.abs(entropies_per_atom)) / n_atoms
                if self.entropy_per_atom > self.e_entropy_tol:
                    return True

            return False

        except Exception:
            # Can't perform check if outcar not valid, or data is missing
            return False

    def correct(self, directory="./"):
        """Perform corrections."""
        # entropy_per_atom is set by check(); it is absent on a fresh or deserialized handler
        if not hasattr(self, "entropy_per_atom"):
            self.check(directory)

        backup(VASP_BACKUP_FILES, directory=directory)
        actions = []
        vi = VaspInput.from_directory(directory)
        ismear = vi["INCAR"].get("ISMEAR", 1)
        sigma = vi["INCAR"].get("SIGMA", 0.2)

        # From F.J. dos Santos and N. Marzari, Phys. Rev. B 107, 195122 (2023),
        # DOI: 10.1103/PhysRevB.107.195122, Eq. (19)
        # For Gaussian smearing (ISMEAR = 0) and small sigma, the electronic free energy is
        # F(sigma) \approx E(0) - gamma * sigma**2 / 2
        # where E(0) = F(sigma --> 0) is the actual ground-state energy, and the
        # smearing entropy term T*S = sigma * S(sigma) scales as sigma**2.
        # For Methfessel-Paxton smearing of order N = ISMEAR >= 1 (M. Methfessel and
        # A.T. Paxton, Phys. Rev. B 40, 3616 (1989)), the broadening function has vanishing
        # moments up to order 2N + 1, so S(sigma) = O(sigma**(2N + 1)) and
        # T*S = O(sigma**(2N + 2)) (dos Santos and Marzari, Eqs. (12), (13) and (24): N = 1
        # removes the terms linear and quadratic in sigma from S).
        # Hence T*S \propto sigma**p with p = 2 for ISMEAR = 0 and p = 2N + 2 otherwise,
        # and the ``optimal'' sigma to reduce to is approximately
        # sigma_new = [E_entropy(new) / E_entropy(current) ]**(1 / p) * sigma_current,
        # Practically, E_entropy(new) = e_entropy_tol (default 1 meV/atom), with a 0.8 safety factor
        if sigma > self.min_sigma:
            exponent = 2 * ismear + 2
            updated_sigma = max(
                self.min_sigma, 0.8 * (self.e_entropy_tol / self.entropy_per_atom) ** (1 / exponent) * sigma
            )
            actions.append(
                {
                    "dict": "INCAR",
                    "action": {"_set": {"SIGMA": updated_sigma}},
                }
            )
        elif ismear != 0:
            # https://vasp.at/wiki/index.php/ISMEAR recommends ISMEAR = 0 if you have
            # no a priori knowledge of your system ("then always use Gaussian smearing"
            actions.append(
                {
                    "dict": "INCAR",
                    "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}},
                }
            )

        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["LargeSigma"], "actions": actions}


class LostMagmomErrorHandler(ErrorHandler):
    """
    Check if a spin-polarized collinear relaxation with IBRION = 2 has lost all of its
    magnetic moments. This is the case if a site moment is above 0.1 muB in the first ionic
    step and none is in the last complete one. A running job is stopped.

    This can happen when the first trial step changes the cell too much. The moments can then
    stay at zero, because each ionic step starts from the orbitals of the previous one. The
    run is repeated from the POSCAR and the MAGMOM of the INCAR with half the POTIM.

    After two corrections per job, a run without moments is accepted. Both corrections count
    toward max_errors of Custodian, which has to be at least 3 for one job and 5 for two.
    MAGMOM has to be set in the INCAR. The site moments are read from the OUTCAR, so LORBIT
    has to be set too.

    List this handler first, so that no other handler corrects the discarded run before it.
    """

    is_monitor = True
    max_num_corrections = 2

    def __init__(self, output_filename: str = "OUTCAR") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the OUTCAR file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        incar = Incar.from_file(os.path.join(directory, "INCAR"))
        if (
            incar.get("IBRION") != 2
            or incar.get("ISPIN", 1) != 2
            or "MAGMOM" not in incar
            or incar.get("LNONCOLLINEAR", False)
            or incar.get("LSORBIT", False)
        ):
            return False

        try:
            # One table per ionic step, and the last one again at the end of the run. For a
            # single atom, a blank line follows instead of the total.
            magmoms = load_outcar(os.path.join(directory, self.output_filename)).read_table_pattern(
                header_pattern=r"magnetization \(x\)\s+# of ion[^\n]+\n-+",
                row_pattern=r"\d+(?:\s+-?\d+\.\d+)*\s+(-?\d+\.\d+)",
                footer_pattern=r"(?:-{10,}|\n)",
                postprocess=float,
                last_one_only=False,
            )
            # A run that lost its moments can still end with a few 0.01 muB on a site.
            return bool(np.max(np.abs(magmoms[0])) > 0.1 and np.max(np.abs(magmoms[-1])) <= 0.1)
        except Exception:
            # Can't perform check if outcar not valid, or data is missing
            return False

    def correct(self, directory="./"):
        """Perform corrections."""
        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        vi = VaspInput.from_directory(directory)
        actions = [{"dict": "INCAR", "action": {"_set": {"POTIM": vi["INCAR"].get("POTIM", 0.5) * 0.5}}}]
        # Without its output, other handlers do not also correct the discarded run.
        actions += [
            {"file": file, "action": {"_file_delete": {"mode": "actual"}}}
            for file in ("CHGCAR", "TAUCAR", "WAVECAR", "OSZICAR", "vasprun.xml", self.output_filename)
        ]
        actions += [
            {"file": "vasp.out", "action": {"_file_create": {"content": ""}}},
            {"file": "POSCAR", "action": {"_file_copy": {"dest": "CONTCAR"}}},
        ]
        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["Lost magmom"], "actions": actions}


class PotimErrorHandler(ErrorHandler):
    """
    Check if a run has excessively large positive energy changes.
    This is typically caused by too large a POTIM. Runs typically
    end up crashing with some other error (e.g. BRMIX) as the geometry
    gets progressively worse.
    """

    is_monitor = True

    def __init__(self, input_filename="POSCAR", output_filename="OSZICAR", dE_threshold=1) -> None:
        """Initialize the handler with the input and output files to check.

        Args:
            input_filename (str): This is the POSCAR file that the run
                started from. Defaults to "POSCAR". Change
                this only if it is different from the default (unlikely).
            output_filename (str): This is the OSZICAR file. Change
                this only if it is different from the default (unlikely).
            dE_threshold (float): The threshold energy change. Defaults to 1eV.
        """
        self.input_filename = input_filename
        self.output_filename = output_filename
        self.dE_threshold = dE_threshold

    def check(self, directory="./") -> bool | None:
        """Check for error."""
        try:
            oszicar = Oszicar(os.path.join(directory, self.output_filename))
            n = len(Poscar.from_file(os.path.join(directory, self.input_filename)).structure)
            max_dE = max(s["dE"] for s in oszicar.ionic_steps[1:]) / n
            if max_dE > self.dE_threshold:
                return True
        except Exception:
            return False
        return None

    def correct(self, directory="./"):
        """Perform corrections."""
        vi = VaspInput.from_directory(directory)
        potim = vi["INCAR"].get("POTIM", 0.5)
        ibrion = vi["INCAR"].get("IBRION", 0)
        if potim < 0.2 and ibrion == 1:
            # RMM-DIIS is sensitive to POTIM, and so is damped MD. VASP advises conjugate
            # gradient when the right POTIM is unknown (https://vasp.at/wiki/Structure_optimization).
            actions = [{"dict": "INCAR", "action": {"_set": {"IBRION": 2}}}]
        elif potim < 0.1:
            # POTIM is already tiny. Nothing left to try.
            return {"errors": ["POTIM"], "actions": None}
        else:
            actions = [{"dict": "INCAR", "action": {"_set": {"POTIM": potim * 0.5}}}]

        backup(VASP_BACKUP_FILES, directory=directory)
        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        return {"errors": ["POTIM"], "actions": actions}


class FrozenJobErrorHandler(ErrorHandler):
    """
    Detects an error when VASP output files have not been updated
    in timeout seconds. Changes ALGO to Normal from Fast and, for
    ionic runs with updated CONTCAR, restarts from CONTCAR so that
    ionic progress is kept.

    After ``correct()`` restarts a job, the handler records an in-memory
    restart timestamp as a floor on file mtimes so stale files from the
    prior attempt get a full timeout window.
    """

    is_monitor = True

    def __init__(self, output_filename: str = "vasp.out", timeout=21_600) -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the file where the stdout for vasp
                is being redirected. Defaults to "vasp.out", which is the
                default redirect used by :class:`custodian.vasp.jobs.VaspJob`.
                ``OUTCAR`` and ``OSZICAR`` are also checked when present so
                block-buffered stdout does not trigger false kills.
            timeout (int): The time in seconds between checks where if there
                is no activity on the monitored output files, the run is
                considered frozen. Defaults to 21600 seconds, i.e., 6 hours.
        """
        self.output_filename = output_filename
        self.timeout = timeout
        self._last_restart_time: float | None = None

    def check(self, directory="./") -> bool | None:
        """Check for error."""
        now = time.time()
        mtimes: list[float] = []
        for fname in dict.fromkeys((self.output_filename, "vasp.out", "OUTCAR", "OSZICAR")):
            try:
                mtimes.append(os.stat(os.path.join(directory, fname)).st_mtime)
            except FileNotFoundError:
                continue
        if not mtimes:
            return None
        last_activity = max(mtimes)
        if self._last_restart_time is not None:
            last_activity = max(last_activity, self._last_restart_time)
        if now - last_activity > self.timeout:
            return True
        return None

    def correct(self, directory="./"):
        """Perform corrections."""
        vi = VaspInput.from_directory(directory)
        actions = []
        if _get_algo(vi["INCAR"]) == "fast":
            actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})
        poscar = os.path.join(directory, "POSCAR")
        contcar = os.path.join(directory, "CONTCAR")
        if (
            vi["INCAR"].get("NSW", 0) > 0
            and vi["INCAR"].get("IBRION", 0) not in {5, 6, 7, 8}
            and is_valid_poscar("CONTCAR", directory)
            and not (os.path.isfile(poscar) and filecmp.cmp(poscar, contcar, shallow=False))
        ):
            # Restart from the last geometry to keep ionic progress.
            actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})
        if not actions:
            # Unfixable error. Just return None for actions.
            return {"errors": ["Frozen job"], "actions": None}

        backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
        VaspModder(vi=vi, directory=directory).apply_actions(actions)
        self._last_restart_time = time.time()

        return {"errors": ["Frozen job"], "actions": actions}


class NonConvergingErrorHandler(ErrorHandler):
    """
    Check if a run is hitting the maximum number of electronic steps at the
    last nionic_steps ionic steps (default=10). If so, change ALGO using a
    multi-step ladder scheme or kill the job.

    In some cases (ALGO=All or ALGO=Normal and ISMEAR < 0), this handler switches to linear
    density mixing as a last resort (https://vasp.at/wiki/AMIX_MAG).
    """

    is_monitor = True

    def __init__(self, output_filename: str = "OSZICAR", nionic_steps=10) -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the OSZICAR file. Change
                this only if it is different from the default (unlikely).
            nionic_steps (int): The threshold number of ionic steps that
                needs to hit the maximum number of electronic steps for the
                run to be considered non-converging.
        """
        self.output_filename = output_filename
        self.nionic_steps = nionic_steps

    def check(self, directory="./"):
        """Check for error."""
        vi = VaspInput.from_directory(directory)
        n_elm = vi["INCAR"].get("NELM", 60)  # number of electronic steps
        try:
            oszicar = Oszicar(os.path.join(directory, self.output_filename))
            elec_steps = oszicar.electronic_steps
            if len(elec_steps) > self.nionic_steps:
                return all(len(e) == n_elm for e in elec_steps[-(self.nionic_steps + 1) : -1])
        except Exception:
            pass
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        incar = (vi := VaspInput.from_directory(directory))["INCAR"]
        algo = _get_algo(incar)
        amin = incar.get("AMIN", 0.1)
        actions = []

        # NOTE: This is the algo_tet handler response.
        if (algo in {"all", "damped"} or (50 <= incar.get("IALGO", 38) <= 59)) and incar.get("ISMEAR", 1) < 0:
            # ALGO=All/Damped / IALGO=5X often fails with ISMEAR < 0. There are two options VASP
            # suggests: 1) Use ISMEAR = 0 (and a small sigma) to get the SCF to converge.
            # 2) Use ALGO = Damped but only *after* an ISMEAR = 0 run where the wavefunction
            # has been stored and read in for the subsequent run.
            #
            # For simplicity, we go with Option 1 here, but if the user wants high-quality
            # DOS then they should consider running a subsequent job with ISMEAR = -5 and
            # ALGO = Damped, provided the wavefunction has been stored.
            actions.append({"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}})
            if incar.get("NEDOS") or incar.get("EMIN") or incar.get("EMAX"):
                warnings.warn(
                    "This looks like a DOS run. You may want to follow-up this job with ALGO = Damped"
                    " and ISMEAR = -5, using the wavefunction from the current job.",
                    UserWarning,
                )

        # NOTE: This is the amin error handler
        # Sometimes an AMIN warning can appear with large unit cell dimensions, so we'll address it now
        if max(Structure.from_file(os.path.join(directory, "CONTCAR")).lattice.abc) > 50 and amin > 0.01:
            actions.append({"dict": "INCAR", "action": {"_set": {"AMIN": 0.01}}})

        # If a hybrid is used, do not set Algo = Fast or VeryFast. Hybrid calculations do not
        # support these algorithms, but no warning is printed.
        # If meta-GGA, go straight to Algo = All. Algo = All is recommended in the VASP
        # manual and some meta-GGAs explicitly say to set Algo = All for proper convergence.
        # Damped is the preferred algorithm for hybrids, so don't switch it back to All (this
        # would also fight UnconvergedErrorHandler, which moves hybrids from All to Damped).
        # I am using "none" here because METAGGA is a string variable and this is the default
        # Not with tetrahedron smearing (ISMEAR < 0), where ALGO = All fails.
        if (
            (incar.get("LHFCALC", False) or incar.get("METAGGA", "none").lower() != "none")
            and algo not in {"all", "damped"}
            and incar.get("ISMEAR", 1) >= 0
            and not _is_potential_only(incar)
        ):
            actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})

        # Ladder from VeryFast to Fast to Normal to All
        # (except for meta-GGAs and hybrids).
        # These progressively switch to more stable but more
        # expensive algorithms.
        if len(actions) == 0:
            if algo == "veryfast":
                # Hybrids do not support Fast or VeryFast.
                faster = "Normal" if incar.get("LHFCALC", False) else "Fast"
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": faster}}})
            elif algo == "fast":
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}})
            elif algo == "normal" and incar.get("ISMEAR", 1) >= 0 and not _is_potential_only(incar):
                actions.append({"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}})
            elif (
                algo == "all" or (algo == "normal" and (incar.get("ISMEAR", 1) < 0 or _is_potential_only(incar)))
            ) and not _uses_linear_mixing(incar):
                # Try linear mixing (https://vasp.at/wiki/AMIX_MAG). Increasing BMIX should only be
                # based on the dielectric eigenvalues in the OUTCAR (https://vasp.at/wiki/BMIX), so
                # there is no further mixing step.
                new_settings = {"ALGO": "Normal", **_linear_mixing(incar)}
                # ICHARG >= 10 is a non-self-consistent run; restarting from atomic densities would make it SCF.
                if incar.get("ICHARG", 0) < 10:
                    new_settings["ICHARG"] = 2
                actions.append({"dict": "INCAR", "action": {"_set": new_settings}})

        if actions:
            backup(VASP_BACKUP_FILES, directory=directory)
            VaspModder(vi=vi, directory=directory).apply_actions(actions)
            return {"errors": ["Non-converging job"], "actions": actions}
        # Unfixable error. Just return None for actions.
        return {"errors": ["Non-converging job"], "actions": None}

    @classmethod
    def from_dict(cls, dct):
        """
        Custom from_dict method to preserve backwards compatibility with
        older versions of Custodian.
        """
        dct.pop("change_algo", None)
        return cls(
            output_filename=dct.get("output_filename", "OSZICAR"),
            nionic_steps=dct.get("nionic_steps", 10),
        )


def _parse_slurm_time(time_limit: str) -> int | None:
    """Convert a Slurm time limit to seconds.

    Slurm accepts "minutes", "minutes:seconds", "hours:minutes:seconds", "days-hours",
    "days-hours:minutes" and "days-hours:minutes:seconds". A bare number is minutes.

    Args:
        time_limit (str): Slurm time limit, e.g. the value of SBATCH_TIMELIMIT.

    Returns:
        int | None: Time limit in seconds, or None if the limit is unlimited.
    """
    time_limit = time_limit.strip()
    if time_limit.upper() in {"UNLIMITED", "INFINITE"}:
        return None
    days, _, clock = time_limit.rpartition("-")
    fields = [int(f) for f in clock.split(":")]
    if days:
        # "days-hours[:minutes[:seconds]]"
        hours, minutes, seconds = [*fields, 0, 0][:3]
    elif len(fields) == 3:
        hours, minutes, seconds = fields
    else:
        # "minutes" or "minutes:seconds"
        hours = 0
        minutes, seconds = [*fields, 0][:2]
    return ((int(days or 0) * 24 + hours) * 60 + minutes) * 60 + seconds


class WalltimeHandler(ErrorHandler):
    """
    Check if a run is nearing the walltime. If so, write a STOPCAR with
    LSTOP or LABORT = .True.. You can specify the walltime either in the init (
    which is unfortunately necessary for SGE and SLURM systems. If you happen
    to be running on a PBS system and the PBS_WALLTIME variable is in the run
    environment, or SBATCH_TIMELIMIT is set on a SLURM system, the wall time
    will be automatically determined if not set.
    """

    is_monitor = True

    # The WalltimeHandler should not terminate as we want VASP to terminate
    # itself naturally with the STOPCAR.
    is_terminating = False

    # This handler will be unrecoverable, but custodian shouldn't raise an
    # error
    raises_runtime_error = False

    def __init__(self, wall_time=None, buffer_time=300, electronic_step_stop=False) -> None:
        """Initialize the handler with a buffer time.

        Args:
            wall_time (int): Total walltime in seconds. If this is None and
                the job is running on a PBS system, the handler will attempt to
                determine the walltime from the PBS_WALLTIME environment
                variable. If the wall time cannot be determined or is not
                set, this handler will have no effect.
            buffer_time (int): The min amount of buffer time in secs at the
                end that the STOPCAR will be written. The STOPCAR is written
                when the time remaining is < the higher of 3 x the average
                time for each ionic step and the buffer time. Defaults to
                300 secs, which is the default polling time of Custodian.
                This is typically sufficient for the current ionic step to
                complete. But if other operations are being performed after
                the run has stopped, the buffer time may need to be increased
                accordingly.
            electronic_step_stop (bool): Whether to check for electronic steps
                instead of ionic steps (e.g. for static runs on large systems or
                static HSE runs, ...). Be careful that results such as density
                or wavefunctions might not be converged at the electronic level.
                Should be used with LWAVE = .True. to be useful. If this is
                True, the STOPCAR is written with LABORT = .TRUE. instead of
                LSTOP = .TRUE.
        """
        if wall_time is not None:
            self.wall_time = wall_time
        elif "PBS_WALLTIME" in os.environ:
            self.wall_time = int(os.environ["PBS_WALLTIME"])
        elif "SBATCH_TIMELIMIT" in os.environ:
            self.wall_time = _parse_slurm_time(os.environ["SBATCH_TIMELIMIT"])
        else:
            self.wall_time = None
        self.buffer_time = buffer_time
        # Sets CUSTODIAN_WALLTIME_START as the start time to use for
        # future jobs in the same batch environment.  Can also be
        # set manually be the user in the batch environment.
        if "CUSTODIAN_WALLTIME_START" in os.environ:
            self.start_time = dt.datetime.strptime(os.environ["CUSTODIAN_WALLTIME_START"], "%a %b %d %H:%M:%S %Z %Y")
        else:
            self.start_time = dt.datetime.now()
            os.environ["CUSTODIAN_WALLTIME_START"] = dt.datetime.strftime(self.start_time, "%a %b %d %H:%M:%S UTC %Y")

        self.electronic_step_stop = electronic_step_stop
        self.electronic_steps_timings = [0]
        self.prev_check_time = self.start_time

    def check(self, directory="./") -> bool:
        """Check for error."""
        if self.wall_time:
            run_time = dt.datetime.now() - self.start_time
            total_secs = run_time.total_seconds()
            try:
                outcar = load_outcar(os.path.join(directory, "OUTCAR"))
            except Exception:  # Can't perform check if Outcar not valid (e.g. file being written)
                return False
            if not self.electronic_step_stop:
                # Determine max time per ionic step.
                outcar.read_pattern({"timings": r"LOOP\+.+real time(.+)"}, postprocess=float)
                time_per_step = np.max(outcar.data.get("timings")) if outcar.data.get("timings", []) else 0
            else:
                # Determine max time per electronic step.
                outcar.read_pattern({"timings": "LOOP:.+real time(.+)"}, postprocess=float)
                time_per_step = np.max(outcar.data.get("timings")) if outcar.data.get("timings", []) else 0

            # If the remaining time is less than average time for 3
            # steps or buffer_time.
            time_left = self.wall_time - total_secs
            if time_left < max(time_per_step * 3, self.buffer_time):
                return True

        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        content = "LSTOP = .TRUE." if not self.electronic_step_stop else "LABORT = .TRUE."
        # Write STOPCAR
        actions = [{"file": "STOPCAR", "action": {"_file_create": {"content": content}}}]

        modder = Modder(actions=[FileActions], directory=directory)
        for action in actions:
            modder.modify(action["action"], action["file"])
        return {"errors": ["Walltime reached"], "actions": None}


class CheckpointHandler(ErrorHandler):
    """
    Checkpoint a long VASP run at a fixed interval.

    Every `interval` seconds, this handler writes a STOPCAR and a chkpt.yaml
    file. The STOPCAR makes VASP stop at the end of the next ionic step. The
    chkpt.yaml file records the checkpoint index. The StoppedRunHandler then
    archives the run and restarts it, so use the two handlers together.

    Custodian counts each checkpoint as two errors, one for each handler, so
    set max_errors to a high value. Avoid combining these two handlers with
    the standard VASP error handlers.
    """

    is_monitor = True

    # The CheckpointHandler should not terminate as we want VASP to terminate
    # itself naturally with the STOPCAR.
    is_terminating = False

    def __init__(self, interval=3600) -> None:
        """Initialize the handler with an interval.

        Args:
            interval (int): Interval at which to checkpoint in seconds.
            Defaults to 3600 (1 hr).
        """
        self.interval = interval
        self.start_time = dt.datetime.now()
        self.chk_counter = 0

    def check(self, directory="./"):
        """Check for error."""
        run_time = dt.datetime.now() - self.start_time
        total_secs = run_time.seconds + run_time.days * 3600 * 24
        return total_secs > self.interval

    def correct(self, directory="./"):
        """Perform corrections."""
        content = "LSTOP = .TRUE."
        chkpt_content = f'Index: {self.chk_counter}\nTime: "{dt.datetime.now()}"'
        self.chk_counter += 1

        # Write STOPCAR
        actions = [
            {"file": "STOPCAR", "action": {"_file_create": {"content": content}}},
            {
                "file": "chkpt.yaml",
                "action": {"_file_create": {"content": chkpt_content}},
            },
        ]

        modder = Modder(actions=[FileActions], directory=directory)
        for action in actions:
            modder.modify(action["action"], action["file"])

        # Reset the clock.
        self.start_time = dt.datetime.now()

        return {"errors": ["Checkpoint reached"], "actions": actions}

    def __str__(self) -> str:
        return f"CheckpointHandler with interval {self.interval}"


class StoppedRunHandler(ErrorHandler):
    """
    Restart a VASP run that the CheckpointHandler stopped.

    After VASP exits, this handler looks for the chkpt.yaml file that the
    CheckpointHandler writes. If it finds one, it archives the run directory
    as vasp.chk.<index>.tar.gz and copies CONTCAR to POSCAR when CONTCAR is a
    valid structure. Custodian then restarts the job from that POSCAR. See
    the CheckpointHandler for how to set max_errors.
    """

    is_monitor = False

    # VASP should stop itself through the STOPCAR, so this handler shouldn't terminate it.
    is_terminating = False

    def __init__(self) -> None:
        """Dummy init."""

    def check(self, directory="./"):
        """Check for error."""
        return os.path.isfile(os.path.join(directory, "chkpt.yaml"))

    def correct(self, directory="./"):
        """Perform corrections."""
        d = loadfn(os.path.join(directory, "chkpt.yaml"))
        i = d["Index"]
        name = shutil.make_archive(os.path.join(directory, f"vasp.chk.{i}"), "gztar", root_dir=directory)

        actions = []
        if is_valid_poscar("CONTCAR", directory):
            actions.append({"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}})

        modder = Modder(actions=[FileActions], directory=directory)
        for action in actions:
            modder.modify(action["action"], action["file"])

        actions.append({"Checkpoint": name})

        return {"errors": ["Stopped run."], "actions": actions}


class PositiveEnergyErrorHandler(ErrorHandler):
    """
    Check if a run has positive absolute energy.
    If so, change ALGO from Fast to Normal or kill the job.
    """

    is_monitor = True

    def __init__(self, output_filename: str = "OSZICAR") -> None:
        """Initialize the handler with the output file to check.

        Args:
            output_filename (str): This is the OSZICAR file. Change
                this only if it is different from the default (unlikely).
        """
        self.output_filename = output_filename

    def check(self, directory="./") -> bool:
        """Check for error."""
        try:
            oszicar = Oszicar(os.path.join(directory, self.output_filename))
            if oszicar.final_energy > 0:
                return True
        except Exception:
            pass
        return False

    def correct(self, directory="./"):
        """Perform corrections."""
        # change ALGO = Fast to Normal if ALGO is !Normal
        vi = VaspInput.from_directory(directory)
        algo = _get_algo(vi["INCAR"])
        if algo != "normal":
            backup(VASP_BACKUP_FILES | {self.output_filename}, directory=directory)
            actions = [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]
            VaspModder(vi=vi, directory=directory).apply_actions(actions)
            return {"errors": ["Positive energy"], "actions": actions}
        # decrease POTIM if ALGO is 'normal' and IBRION != -1 (i.e. it's not a static calculation)
        # IBRION defaults to -1 for NSW = -1 or 0, and to 0 otherwise (https://vasp.at/wiki/IBRION).
        ibrion = vi["INCAR"].get("IBRION", -1 if vi["INCAR"].get("NSW", 0) in (-1, 0) else 0)
        if algo == "normal" and ibrion > -1:
            potim = round(vi["INCAR"].get("POTIM", 0.5) / 2.0, 2)
            actions = [{"dict": "INCAR", "action": {"_set": {"POTIM": potim}}}]
            VaspModder(vi=vi, directory=directory).apply_actions(actions)
            return {"errors": ["Positive energy"], "actions": actions}
        # Unfixable error. Just return None for actions.
        return {"errors": ["Positive energy"], "actions": None}
