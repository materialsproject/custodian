"""Created on Jun 1, 2012."""

import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import warnings
from glob import glob
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from monty.io import zopen
from monty.os.path import zpath
from pymatgen.analysis.molecule_structure_comparator import CovalentRadius
from pymatgen.core import DummySpecies, Element, Lattice
from pymatgen.io.vasp.inputs import Incar, Kpoints, Structure, VaspInput
from pymatgen.symmetry.bandstructure import HighSymmKpath
from pymatgen.util.testing import MatSciTest

from custodian.custodian import Custodian, Job
from custodian.utils import tracked_lru_cache
from custodian.vasp.handlers import (
    MAX_CLOSE_CONTACT_STRAIN,
    MIN_COVALENT_DISTANCE_RATIO,
    AliasingErrorHandler,
    CheckpointHandler,
    DriftErrorHandler,
    FrozenJobErrorHandler,
    IncorrectSmearingHandler,
    KspacingMetalHandler,
    LargeSigmaHandler,
    LostMagmomErrorHandler,
    LrfCommutatorHandler,
    MeshSymmetryErrorHandler,
    NonConvergingErrorHandler,
    PositiveEnergyErrorHandler,
    PotimErrorHandler,
    StdErrHandler,
    StoppedRunHandler,
    UnconvergedErrorHandler,
    VaspErrorHandler,
    WalltimeHandler,
    _get_algo,
    _min_covalent_distance_ratio,
)
from custodian.vasp.interpreter import VaspModder
from tests.conftest import TEST_FILES

__author__ = "Shyue Ping Ong, Stephen Dacek, Janosh Riebesell"
__copyright__ = "Copyright 2012, The Materials Project"
__version__ = "0.1"
__maintainer__ = "Shyue Ping Ong"
__email__ = "shyue@mit.edu"
__date__ = "Jun 1, 2012"

CWD = os.getcwd()
os.environ.setdefault("PMG_VASP_PSP_DIR", TEST_FILES)


@pytest.fixture(autouse=True)
def _clear_tracked_cache() -> None:
    """Clear the cache of the stored functions between the tests."""

    tracked_lru_cache.tracked_cache_clear()


def copy_tmp_files(tmp_path: str, *file_paths: str) -> None:
    for file_path in file_paths:
        for ext in (".gz", ".bz2"):
            # TODO remove this when https://github.com/materialsvirtuallab/monty/pull/682
            # is released
            file_path = file_path.removesuffix(ext)
        src_path = zpath(f"{TEST_FILES}/{file_path}")
        dst_path = f"{tmp_path}/{os.path.basename(src_path)}"
        if os.path.isdir(src_path):
            shutil.copytree(src_path, dst_path)
        else:
            shutil.copy(src_path, dst_path)
    os.chdir(tmp_path)


class VaspErrorHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, *glob("*", root_dir=TEST_FILES))

    def test_frozen_job(self) -> None:
        handler = FrozenJobErrorHandler()
        dct = handler.correct()
        assert dct["errors"] == ["Frozen job"]
        assert Incar.from_file("INCAR")["ALGO"] == "Normal"

    def test_algotet(self) -> None:
        shutil.copy("INCAR.algo_tet_only", "INCAR")
        handler = VaspErrorHandler("vasp.algo_tet_only")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["algo_tet"]
        assert dct["actions"] == [{"action": {"_set": {"ALGO": "Fast"}}, "dict": "INCAR"}]
        assert handler.error_count["algo_tet"] == 1

        # 2nd error should set ISMEAR to 0.
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["algo_tet"]
        assert handler.error_count["algo_tet"] == 2
        assert dct["actions"] == [{"action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}, "dict": "INCAR"}]

    def test_subspace(self) -> None:
        handler = VaspErrorHandler("vasp.subspace")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["subspacematrix"]
        assert dct["actions"] == [{"action": {"_set": {"LREAL": False}}, "dict": "INCAR"}]

        # 2nd error should set PREC to accurate.
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["subspacematrix"]
        assert dct["actions"] == [{"action": {"_set": {"PREC": "Accurate"}}, "dict": "INCAR"}]

    def test_check_correct(self) -> None:
        handler = VaspErrorHandler("vasp.ksymm")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["ksymm"]
        assert dct["actions"] == [{"action": {"_set": {"SYMPREC": 1.0e-6}}, "dict": "INCAR"}]

        handler = VaspErrorHandler("vasp.ksymm", errors_subset_to_catch=["eddrmm"])
        assert not handler.check()

        handler = VaspErrorHandler("vasp.sgrcon")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["rot_matrix"]
        assert {a["dict"] for a in dct["actions"]} == {"KPOINTS"}

        handler = VaspErrorHandler("vasp.real_optlay")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["real_optlay"]
        assert dct["actions"] == [{"action": {"_set": {"LREAL": False}}, "dict": "INCAR"}]

    def test_mesh_symmetry(self) -> None:
        handler = MeshSymmetryErrorHandler("vasp.ibzkpt")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["mesh_symmetry"]
        assert dct["actions"] == [{"action": {"_set": {"generation_style": "Gamma"}}, "dict": "KPOINTS"}]
        kpoints = Kpoints.from_file("KPOINTS")
        assert kpoints.style == Kpoints.supported_modes.Gamma
        assert tuple(kpoints.kpts[0]) == (8, 2, 2)

    def test_brions(self) -> None:
        shutil.copy("INCAR.ibrion", "INCAR")
        handler = VaspErrorHandler("vasp.brions")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["brions"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 1
        assert incar["POTIM"] == pytest.approx(1.5)

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["brions"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 2
        assert incar["POTIM"] == pytest.approx(0.5)

    def test_dentet(self) -> None:
        # ensure we use a very small, Monkhorst-Pack k-point grid to check all handler functionality
        Kpoints(style="Monkhorst").write_file("KPOINTS")

        handler = VaspErrorHandler("vasp.dentet")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["dentet"]
        assert dct["actions"] == [{"action": {"_set": {"generation_style": "Gamma"}}, "dict": "KPOINTS"}]

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["dentet"]
        assert dct["actions"] == [
            {"action": {"_set": {"kpoints": ((3, 2, 1),), "generation_style": "Gamma"}}, "dict": "KPOINTS"}
        ]

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["dentet"]
        assert dct["actions"] == [{"action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}, "dict": "INCAR"}]

    def test_zbrent(self) -> None:
        handler = VaspErrorHandler("vasp.zbrent")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 2
        assert incar["EDIFF"] == 1e-06
        assert incar["NELMIN"] == 8

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 1
        assert incar["EDIFF"] == 1e-07
        assert incar["NELMIN"] == 8

        shutil.copy(f"{TEST_FILES}/INCAR", f"{self.tmp_path}/INCAR")
        handler = VaspErrorHandler("vasp.zbrent")
        handler.vtst_fixes = True
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 3
        assert incar["IOPT"] == 7
        assert incar["POTIM"] == 0
        assert incar["EDIFF"] == 1e-06
        assert incar["NELMIN"] == 8

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 3
        assert incar["IOPT"] == 7
        assert incar["POTIM"] == 0
        assert incar["EDIFF"] == 1e-07
        assert incar["NELMIN"] == 8

        shutil.copy("INCAR.ediff", "INCAR")
        handler = VaspErrorHandler("vasp.zbrent")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 2
        assert incar["EDIFF"] == 1e-07
        assert incar["NELMIN"] == 8

        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zbrent"]
        incar = Incar.from_file("INCAR")
        assert incar["IBRION"] == 1
        assert incar["EDIFF"] == 1e-08
        assert incar["NELMIN"] == 8

    def test_brmix(self) -> None:
        handler = VaspErrorHandler("vasp.brmix")
        assert handler.check() is True
        Path("TAUCAR").write_text("dummy")

        # The first (no good OUTCAR) correction: linear mixing (ISPIN = 2)
        dct = handler.correct()
        assert dct["errors"] == ["brmix"]
        assert dct["actions"] == [
            {
                "dict": "INCAR",
                "action": {"_set": {"AMIX": 0.2, "BMIX": 0.0001, "AMIX_MAG": 0.8, "BMIX_MAG": 0.0001}},
            }
        ]
        assert os.path.isfile("CHGCAR")

        # The next correction: Monkhorst-Pack 8x2x2 -> Gamma-centered odd mesh
        handler.correct()
        vi = VaspInput.from_directory(".")
        assert vi["INCAR"]["BMIX"] == 0.0001
        assert os.path.isfile("CHGCAR")
        assert vi["KPOINTS"].style == Kpoints.supported_modes.Gamma
        assert tuple(vi["KPOINTS"].kpts[0]) == (9, 3, 3)

        # The next correction check ISYM and no CHGCAR
        handler.correct()
        vi = VaspInput.from_directory(".")
        assert vi["INCAR"]["ISYM"] == 0
        assert not os.path.isfile("CHGCAR")
        assert not os.path.isfile("TAUCAR")

        shutil.copy("INCAR.nelect", "INCAR")
        handler = VaspErrorHandler("vasp.brmix")
        assert handler.check() is False
        dct = handler.correct()
        assert dct["errors"] == []

    def test_too_few_bands(self) -> None:
        shutil.copytree(f"{TEST_FILES}/too_few_bands", self.tmp_path, dirs_exist_ok=True, symlinks=True)
        os.chdir(self.tmp_path)
        shutil.copy("INCAR", "INCAR.orig")
        handler = VaspErrorHandler("vasp.too_few_bands")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["too_few_bands"]
        assert dct["actions"] == [{"action": {"_set": {"NBANDS": 501}}, "dict": "INCAR"}]

    def test_rot_matrix(self) -> None:
        shutil.copytree(f"{TEST_FILES}/poscar_error", self.tmp_path, dirs_exist_ok=True, symlinks=True)
        os.chdir(self.tmp_path)
        shutil.copy("KPOINTS", "KPOINTS.orig")
        handler = VaspErrorHandler()
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["rot_matrix"]

    def test_rot_matrix_vasp6(self) -> None:
        handler = VaspErrorHandler("vasp6.sgrcon")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["rot_matrix"]

    def test_coef(self) -> None:
        handler = VaspErrorHandler("vasp6.coef")
        handler.check()
        dct = handler.correct()
        assert dct["actions"] == [{"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}}]

        handler = VaspErrorHandler("vasp6.coef2")
        handler.check()
        dct = handler.correct()
        assert dct["actions"] == [{"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}}]

    def test_as_from_dict(self) -> None:
        handler = VaspErrorHandler("random_name")
        h2 = VaspErrorHandler.from_dict(handler.as_dict())
        assert isinstance(h2, VaspErrorHandler)
        assert h2.output_filename == "random_name"

    def test_pssyevx_pdsyevx(self) -> None:
        incar_orig = Incar.from_file("INCAR")
        # Joining tests for these three tags as they have identical handling
        for error_name in ("pssyevx", "pdsyevx"):
            handler = VaspErrorHandler(f"vasp.{error_name}")
            assert handler.check() is True
            assert handler.correct()["errors"] == [error_name]
            incar = Incar.from_file("INCAR")
            assert incar["ALGO"] == "Normal"
            incar_orig.write_file("INCAR")

    def test_eddrmm(self) -> None:
        shutil.copy("CONTCAR.eddav_eddrmm", "CONTCAR")
        handler = VaspErrorHandler("vasp.eddrmm")
        assert handler.check() is True
        for fname in ("CHGCAR", "TAUCAR", "WAVECAR"):
            Path(fname).write_text("dummy")
        assert handler.correct()["errors"] == ["eddrmm"]
        for fname in ("CHGCAR", "TAUCAR", "WAVECAR"):
            assert not os.path.isfile(fname)
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Normal"
        assert handler.correct()["errors"] == ["eddrmm"]
        incar = Incar.from_file("INCAR")
        assert incar["POTIM"] == 0.25
        p = Structure.from_file("POSCAR")
        c = Structure.from_file("CONTCAR")
        assert p == c

    def test_nicht_konv(self) -> None:
        handler = VaspErrorHandler("vasp.nicht_konvergent")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["nicht_konv"]
        incar = Incar.from_file("INCAR")
        assert incar["LREAL"] is False

    def test_edddav(self) -> None:
        shutil.copy("CONTCAR.eddav_eddrmm", "CONTCAR")
        handler = VaspErrorHandler("vasp.edddav2")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["edddav"]
        incar = Incar.from_file("INCAR")
        assert incar["NCORE"] == 2
        p = Structure.from_file("POSCAR")
        c = Structure.from_file("CONTCAR")
        assert p == c

        handler = VaspErrorHandler("vasp.edddav")
        assert handler.check() is True
        Path("TAUCAR").write_text("dummy")
        assert handler.correct()["errors"] == ["edddav"]
        assert not os.path.isfile("CHGCAR")
        assert not os.path.isfile("TAUCAR")
        p = Structure.from_file("POSCAR")
        c = Structure.from_file("CONTCAR")
        assert p == c

    def test_gradient_not_orthogonal(self) -> None:
        handler = VaspErrorHandler("vasp.gradient_not_orthogonal")
        assert handler.check() is True
        assert "grad_not_orth" in handler.correct()["errors"]
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Fast"

        shutil.copy("INCAR.gga_all", "INCAR")
        handler = VaspErrorHandler("vasp.gradient_not_orthogonal")
        assert handler.check() is True
        assert "grad_not_orth" in handler.correct()["errors"]
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Normal"

        shutil.copy("INCAR.hybrid_normal", "INCAR")
        handler = VaspErrorHandler("vasp.gradient_not_orthogonal")
        assert handler.check() is True
        assert "grad_not_orth" in handler.correct()["errors"]
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Normal"

        shutil.copy("INCAR.hybrid_all", "INCAR")
        handler = VaspErrorHandler("vasp.gradient_not_orthogonal")
        assert handler.check() is True
        assert "grad_not_orth" in handler.correct()["errors"]
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Normal"

        shutil.copy("INCAR.metagga_all", "INCAR")
        handler = VaspErrorHandler("vasp.gradient_not_orthogonal")
        assert handler.check() is True
        assert "grad_not_orth" in handler.correct()["errors"]
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"] == "Normal"

    def test_rhosyg(self) -> None:
        handler = VaspErrorHandler("vasp.rhosyg")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["rhosyg"]
        incar = Incar.from_file("INCAR")
        assert incar["SYMPREC"] == 0.0001
        assert handler.correct()["errors"] == ["rhosyg"]
        incar = Incar.from_file("INCAR")
        assert incar["ISYM"] == 0

    def test_rhosyg_vasp6(self) -> None:
        handler = VaspErrorHandler("vasp6.rhosyg")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["rhosyg"]
        incar = Incar.from_file("INCAR")
        assert incar["SYMPREC"] == 0.0001
        assert handler.correct()["errors"] == ["rhosyg"]
        incar = Incar.from_file("INCAR")
        assert incar["ISYM"] == 0

    def test_hnform(self) -> None:
        handler = VaspErrorHandler("vasp.hnform")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["hnform"]
        incar = Incar.from_file("INCAR")
        assert incar["ISYM"] == 0

    def test_bravais(self) -> None:
        handler = VaspErrorHandler("vasp6.bravais")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["bravais"]
        incar = Incar.from_file("INCAR")
        assert incar["SYMPREC"] == 1e-6

        # SYMPREC already <= 1e-6 and ISYM unset: turn off symmetry (used to raise TypeError).
        incar.pop("ISYM", None)
        incar.write_file("INCAR")
        assert handler.check() is True
        assert handler.correct()["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
        assert Incar.from_file("INCAR")["ISYM"] == 0

        shutil.copy("INCAR.symprec", "INCAR")
        handler = VaspErrorHandler("vasp6.bravais")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["bravais"]
        assert dct["actions"] == []  # SYMPREC = 1e-8 and ISYM = 0 already: unrecoverable

    def test_posmap_and_pricelv(self) -> None:
        incar_orig = Incar.from_file("INCAR")
        # Joining tests for these three tags as they have identical handling
        for error_name in ("posmap", "posmap-6", "pricelv"):
            if error_name == "posmap-6":
                vasp_std_out = "vasp6.posmap"
                error_name = "posmap"
            else:
                vasp_std_out = f"vasp.{error_name}"

            handler = VaspErrorHandler(vasp_std_out)
            assert handler.check() is True
            assert handler.correct()["errors"] == [error_name]
            incar = Incar.from_file("INCAR")
            assert incar["SYMPREC"] == pytest.approx(1e-6)

            assert handler.check() is True
            assert handler.correct()["errors"] == [error_name]
            incar = Incar.from_file("INCAR")
            assert incar["SYMPREC"] == pytest.approx(1e-4)

            assert handler.check() is True
            assert handler.correct()["errors"] == [error_name]
            incar = Incar.from_file("INCAR")
            assert incar["ISYM"] == 0

            incar_orig.write_file("INCAR")

    def test_point_group(self) -> None:
        handler = VaspErrorHandler("vasp.point_group")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["point_group"]
        incar = Incar.from_file("INCAR")
        assert incar["ISYM"] == 0

    def test_symprec_noise(self) -> None:
        handler = VaspErrorHandler("vasp.symprec_noise")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["symprec_noise"]
        incar = Incar.from_file("INCAR")
        assert incar["SYMPREC"] == 1e-06

    def test_dfpt_ncore(self) -> None:
        handler = VaspErrorHandler("vasp.dfpt_ncore")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["dfpt_ncore"]
        incar = Incar.from_file("INCAR")
        assert "NPAR" not in incar
        assert "NCORE" not in incar

    def test_finite_difference_ncore(self) -> None:
        handler = VaspErrorHandler("vasp.fd_ncore")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["dfpt_ncore"]
        incar = Incar.from_file("INCAR")
        assert "NPAR" not in incar
        assert "NCORE" not in incar

    def test_point_group_vasp6(self) -> None:
        # the error message is formatted differently in VASP6 compared to VASP5
        handler = VaspErrorHandler("vasp6.point_group")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["point_group"]
        incar = Incar.from_file("INCAR")
        assert incar["ISYM"] == 0

    def test_kpoints_trans_vasp6(self) -> None:
        # VASP 6 boxes this error and wraps it over two lines
        handler = VaspErrorHandler("vasp6.kpoints_trans")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["kpoints_trans"]
        assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
        assert handler.check() is True
        assert handler.correct()["actions"] == []  # unrecoverable once symmetry is off

    def test_inv_rot_matrix_vasp6(self) -> None:
        # the error message is formatted differently in VASP6 compared to VASP5
        handler = VaspErrorHandler("vasp6.inv_rot_mat")
        assert handler.check() is True
        assert handler.correct()["errors"] == ["inv_rot_mat"]
        assert Kpoints.from_file("KPOINTS").style == Kpoints.supported_modes.Gamma
        assert Incar.from_file("INCAR")["SYMPREC"] == 1e-5

    def test_bzint_vasp6(self) -> None:
        # the BZINT error message is formatted differently in VASP6 compared to VASP5
        handler = VaspErrorHandler("vasp6.bzint")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["tet"]
        incar = Incar.from_file("INCAR")
        assert incar["ISMEAR"] == 0
        assert incar["SIGMA"] == 0.05

    def test_too_large_kspacing(self) -> None:
        shutil.copy("INCAR.kspacing", "INCAR")
        os.remove("KPOINTS")
        VaspInput.from_directory(".")
        handler = VaspErrorHandler("vasp.dentet")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["dentet"]
        assert dct["actions"] == [{"action": {"_set": {"KSPACING": 1.333333, "KGAMMA": True}}, "dict": "INCAR"}]

    def test_nbands_not_sufficient(self) -> None:
        handler = VaspErrorHandler("vasp.nbands_not_sufficient")
        shutil.copy("OUTCAR_auto_nbands", "OUTCAR")
        assert handler.check() is True
        dct = handler.correct()
        assert "nbands_not_sufficient" in dct["errors"]
        # The OUTCAR fixture reports NBANDS= 64, more than the default (9). NBANDS must not be lowered,
        # and rerunning with the NBANDS that VASP already used would not help, so this is unrecoverable.
        assert dct["actions"] == []

    def test_too_few_bands_round_error(self) -> None:
        # originally there are NBANDS= 7
        # correction should increase it
        shutil.copy("INCAR.too_few_bands_round_error", "INCAR")
        handler = VaspErrorHandler("vasp.too_few_bands_round_error")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["too_few_bands"]
        assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"NBANDS": 8}}}]

    def test_set_core_wf(self) -> None:
        handler = VaspErrorHandler("vasp.set_core_wf")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["set_core_wf"]
        assert dct["actions"] is None

    def test_read_error(self) -> None:
        handler = VaspErrorHandler("vasp.read_error")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["read_error"]
        assert dct["actions"] is None

    def test_harris(self) -> None:
        handler = VaspErrorHandler("vasp.harris")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["spin_polarized_harris"]
        assert dct["actions"] is None

    def test_amin(self) -> None:
        # Cell with at least one dimension >= 50 A, but AMIN > 0.01, and calculation not yet complete
        shutil.copy("INCAR.amin", "INCAR")
        handler = VaspErrorHandler("vasp.amin")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["amin"]
        assert dct["actions"] == [{"action": {"_set": {"AMIN": 0.01}}, "dict": "INCAR"}]

    def test_eddiag(self) -> None:
        # subspace rotation error
        os.remove("CONTCAR")
        shutil.copy("INCAR.amin", "INCAR")
        handler = VaspErrorHandler("vasp.eddiag")
        handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["eddiag"]
        # first check that no CONTCAR exists, only action should be updating INCAR
        # ALGO = Fast --> ALGO = Normal
        assert dct["actions"] == [{"action": {"_set": {"ALGO": "Normal"}}, "dict": "INCAR"}]

        # now ALGO = Normal with ISMEAR = -5: ALGO = All would trigger algo_tet, so no
        # actions (not even the CONTCAR copy) are returned and the error is unrecoverable
        shutil.copy("CONTCAR.eddiag", "CONTCAR")
        handler = VaspErrorHandler("vasp.eddiag")
        handler.check()
        dct = handler.correct()
        assert dct["actions"] == []

    def test_auto_nbands(self) -> None:
        # auto_nbands is only a warning and never fails the job.
        shutil.copy("OUTCAR_auto_nbands", "OUTCAR")
        handler = VaspErrorHandler(zpath("vasp.auto_nbands"))
        with pytest.warns(UserWarning, match="NBANDS seems to be too high"):
            assert handler.check() is False
        assert handler.errors == set()

    def test_auto_nbands_partial_outcar(self) -> None:
        # VaspErrorHandler is a monitor, so it can read an OUTCAR that VASP is still writing.
        full_outcar = Path("OUTCAR_auto_nbands").read_text()
        cut_after = "energy(sigma->0) =      -"
        Path("OUTCAR").write_text(full_outcar[: full_outcar.index(cut_after) + len(cut_after)])
        handler = VaspErrorHandler(zpath("vasp.auto_nbands"))
        assert handler.check() is False
        assert handler.errors == set()

    def test_auto_nbands_bad_parallelization(self, recwarn) -> None:
        shutil.copy("OUTCAR_auto_nbands_parallel", "OUTCAR")
        # hacky way to deal with custodian CI unzipping test files
        Incar.from_file(zpath("INCAR.auto_nbands_parallel")).write_file("INCAR")
        handler = VaspErrorHandler(zpath("vasp.auto_nbands"))
        assert handler.check() is False  # NBANDS = 64 < 2 * NELECT, so no warning either
        assert handler.errors == set()
        assert not [w for w in recwarn if "NBANDS" in str(w.message)]


class AliasingErrorHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, *glob("aliasing/*", root_dir=TEST_FILES))

    def test_aliasing(self) -> None:
        handler = AliasingErrorHandler("vasp.aliasing")
        handler.check()
        dct = handler.correct()

        assert dct["errors"] == ["aliasing"]
        assert dct["actions"] == [
            {"action": {"_set": {"NGX": 34}}, "dict": "INCAR"},
            {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
            {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
            {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}},
        ]

    def test_aliasing_incar(self) -> None:
        shutil.copy("INCAR", "INCAR.orig")
        handler = AliasingErrorHandler("vasp.aliasing_incar")
        handler.check()
        dct = handler.correct()

        assert dct["errors"] == ["aliasing_incar"]
        assert dct["actions"] == [
            {"action": {"_unset": {"NGY": 1, "NGZ": 1}}, "dict": "INCAR"},
            {"file": "CHGCAR", "action": {"_file_delete": {"mode": "actual"}}},
            {"file": "TAUCAR", "action": {"_file_delete": {"mode": "actual"}}},
            {"file": "WAVECAR", "action": {"_file_delete": {"mode": "actual"}}},
        ]

        incar = Incar.from_file("INCAR.orig")
        incar["ICHARG"] = 10
        incar.write_file("INCAR")
        dct = handler.correct()
        assert dct["errors"] == ["aliasing_incar"]
        assert dct["actions"] == [{"action": {"_unset": {"NGY": 1, "NGZ": 1}}, "dict": "INCAR"}]


class UnconvergedErrorHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, *glob("unconverged/*", root_dir=TEST_FILES))

    def test_check_correct_electronic(self) -> None:
        shutil.copy("vasprun.xml.electronic", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "Normal"}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }
        tracked_lru_cache.tracked_cache_clear()

        shutil.copy("vasprun.xml.electronic_veryfast", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert dct == {"actions": [{"action": {"_set": {"ALGO": "Fast"}}, "dict": "INCAR"}], "errors": ["Unconverged"]}
        tracked_lru_cache.tracked_cache_clear()

        shutil.copy("vasprun.xml.electronic_normal", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "All", "ISEARCH": 1}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }
        tracked_lru_cache.tracked_cache_clear()

        shutil.copy("vasprun.xml.electronic_metagga_fast", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "All", "ISEARCH": 1}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }
        tracked_lru_cache.tracked_cache_clear()

        shutil.copy("vasprun.xml.electronic_hybrid_fast", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        # ISMEAR = -5, so ALGO = All is not an option
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "Normal"}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }
        tracked_lru_cache.tracked_cache_clear()

        shutil.copy("vasprun.xml.electronic_hybrid_all", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        # ISMEAR = -5, so leave ALGO = All rather than go on to Damped
        assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]

    def test_check_correct_electronic_repeat(self) -> None:
        shutil.copy("vasprun.xml.electronic2", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "All", "ISEARCH": 1}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }

    def test_check_correct_ionic(self) -> None:
        shutil.copy("vasprun.xml.ionic", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]

    def test_check_correct_scan(self) -> None:
        shutil.copy("vasprun.xml.scan", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert {"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}} in dct["actions"]

    def test_amin(self) -> None:
        shutil.copy("vasprun.xml.electronic_amin", "vasprun.xml")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"AMIN": 0.01}}}]

    def test_as_from_dict(self) -> None:
        handler = UnconvergedErrorHandler("random_name.xml")
        h2 = UnconvergedErrorHandler.from_dict(handler.as_dict())
        assert isinstance(h2, UnconvergedErrorHandler)
        assert h2.output_filename == "random_name.xml"

    def test_correct_normal_with_condition(self) -> None:
        shutil.copy("vasprun.xml.electronic_normal", "vasprun.xml")  # Reuse an existing file
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Unconverged"]
        assert dct == {
            "actions": [{"action": {"_set": {"ALGO": "All", "ISEARCH": 1}}, "dict": "INCAR"}],
            "errors": ["Unconverged"],
        }

    def test_psmaxn(self) -> None:
        shutil.copy("vasprun.xml.electronic", "vasprun.xml")
        shutil.copy(f"{TEST_FILES}/large_cell_real_optlay/OUTCAR", "OUTCAR")
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert set(dct["errors"]) == {"Unconverged", "psmaxn"}
        assert dct["actions"] == [
            {"action": {"_set": {"ALGO": "Normal"}}, "dict": "INCAR"},
            {"dict": "INCAR", "action": {"_set": {"LREAL": False}}},
        ]
        tracked_lru_cache.tracked_cache_clear()

    def test_uncorrectable(self) -> None:
        # ALGO = Normal, ISMEAR = -5 and the linear-mixing recipe already in place
        text = Path("vasprun.xml.unconverged_unfixable").read_text()
        for key in ("BMIX", "BMIX_MAG"):
            text = text.replace(f'<i name="{key}">      0.00100000</i>', f'<i name="{key}">      0.00010000</i>')
        text = text.replace('<i name="AMIX_MAG">', '<i name="AMIX">      0.20000000</i>\n  <i name="AMIX_MAG">')
        Path("vasprun.xml").write_text(text)
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert set(dct["errors"]) == {"Unconverged"}
        assert dct["actions"] is None

    def test_linear_mixing_last_resort(self) -> None:
        """The last-resort mixing follows the VASP wiki recipe, without NELMDL."""
        shutil.copy("vasprun.xml.unconverged_unfixable", "vasprun.xml")  # old recipe: BMIX = 0.001
        handler = UnconvergedErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["actions"] == [
            {
                "dict": "INCAR",
                "action": {
                    "_set": {
                        "ISTART": 1,
                        "ALGO": "Normal",
                        "AMIX": 0.2,
                        "BMIX": 0.0001,
                        "AMIX_MAG": 0.8,
                        "BMIX_MAG": 0.0001,
                    }
                },
            }
        ]


class IncorrectSmearingHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "scan_metal/INCAR", "scan_metal/vasprun.xml")

    def test_check_correct_scan_metal(self) -> None:
        handler = IncorrectSmearingHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["IncorrectSmearing"]
        incar = Incar.from_file("INCAR")
        assert incar["ISMEAR"] == 2
        assert incar["SIGMA"] == 0.2


class IncorrectSmearingHandlerStaticTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "static_smearing/INCAR", "static_smearing/vasprun.xml")

    def test_check_correct_scan_metal(self) -> None:
        handler = IncorrectSmearingHandler()
        assert not handler.check()


class IncorrectSmearingHandlerFermiTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "fermi_smearing/INCAR", "fermi_smearing/vasprun.xml")

    def test_check_correct_scan_metal(self) -> None:
        handler = IncorrectSmearingHandler()
        assert not handler.check()


class KspacingMetalHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "scan_metal/INCAR", "scan_metal/vasprun.xml")

    def test_check_correct_scan_metal(self) -> None:
        handler = KspacingMetalHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["ScanMetal"]
        assert Incar.from_file("INCAR")["KSPACING"] == 0.22
        os.remove("vasprun.xml")

    def test_check_with_non_kspacing_wf(self) -> None:
        shutil.copy(f"{TEST_FILES}/INCAR", f"{self.tmp_path}/INCAR")
        shutil.copy(f"{TEST_FILES}/vasprun.xml", f"{self.tmp_path}/vasprun.xml")
        handler = KspacingMetalHandler(output_filename=f"{self.tmp_path}/vasprun.xml")
        assert handler.check() is False


class LargeSigmaHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, *glob("large_sigma/*", root_dir=TEST_FILES))

    def test_check_correct_large_sigma(self) -> None:
        # first check should reduce sigma
        handler = LargeSigmaHandler(output_filename=zpath("OUTCAR_fail_sigma_check"))
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["LargeSigma"]
        assert Incar.from_file("INCAR")["SIGMA"] == pytest.approx(0.1115, rel=1.0e-3)

        # second check should find that sigma is correct as-is
        handler = LargeSigmaHandler(output_filename=zpath("OUTCAR_pass_sigma_check"))
        assert not handler.check()

    @pytest.mark.parametrize(("ismear", "exponent"), [(0, 2), (1, 4), (2, 6)])
    def test_correct_sigma_exponent(self, ismear: int, exponent: int) -> None:
        # T*S scales as sigma**2 for Gaussian and sigma**(2N + 2) for Methfessel-Paxton order N
        incar = Incar.from_file("INCAR")
        incar["ISMEAR"] = ismear
        incar.write_file("INCAR")
        sigma = incar["SIGMA"]

        reference = LargeSigmaHandler(output_filename=zpath("OUTCAR_fail_sigma_check"))
        assert reference.check()
        entropy_per_atom = reference.entropy_per_atom

        # correct() on a deserialized handler must work without a prior check()
        handler = LargeSigmaHandler.from_dict(reference.as_dict())
        assert not hasattr(handler, "entropy_per_atom")
        dct = handler.correct()
        assert dct["errors"] == ["LargeSigma"]
        expected = 0.8 * (handler.e_entropy_tol / entropy_per_atom) ** (1 / exponent) * sigma
        assert Incar.from_file("INCAR")["SIGMA"] == pytest.approx(expected, rel=1e-10)

    def test_no_crash_on_partial_output(self) -> None:
        # ensure that the handler doesn't crash when the OUTCAR isn't completely written
        # this prevents jobs from being killed when the handler itself crashes

        orig_outcar_path = Path(zpath("OUTCAR_pass_sigma_check"))
        new_outcar_name = str(orig_outcar_path.parent.resolve() / f"temp_{orig_outcar_path.name}")
        shutil.copy(orig_outcar_path, new_outcar_name)

        # simulate this behavior by manually removing one of the electronic
        # entropy lines that the handler searches for
        with zopen(new_outcar_name, "rt") as f:
            data = f.read().splitlines()

        for rm_idx in range(len(data) - 1, 0, -1):
            if "T*S" in data[rm_idx]:
                data.pop(rm_idx)
                break

        with zopen(new_outcar_name, "wt") as f:
            f.write("\n".join(data))

        handler = LargeSigmaHandler(output_filename=zpath("OUTCAR_partial_output"))
        assert not handler.check()


class ZpotrfErrorHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(
            self.tmp_path,
            "zpotrf/INCAR",
            "zpotrf/POSCAR",
            "zpotrf/OSZICAR.empty",
            "zpotrf/vasp.out",
            "zpotrf/OSZICAR.one_step",
        )

    def test_first_step(self) -> None:
        shutil.copy("OSZICAR.empty", "OSZICAR")
        s1 = Structure.from_file("POSCAR")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        s2 = Structure.from_file("POSCAR")
        # No close contacts in this structure, so no strain and no POTIM change.
        assert s2.volume == pytest.approx(s1.volume)
        assert s1.volume == pytest.approx(64.346221)
        assert not any(a["dict"] == "POSCAR" for a in dct["actions"] if "dict" in a)
        assert "POTIM" not in Incar.from_file("INCAR")

    @pytest.mark.parametrize(("fe_o_dist", "capped"), [(1.4, False), (0.8, True)])
    def test_first_step_close_contact(self, fe_o_dist, capped) -> None:
        shutil.copy("OSZICAR.empty", "OSZICAR")
        s1 = Structure.from_file("POSCAR")
        # Move one O next to Fe (r_cov sum ~2.08 A) to create a close contact.
        coords = s1[2].coords.copy()
        coords[0] += fe_o_dist
        s1.replace(4, "O", coords, coords_are_cartesian=True)
        s1.to(filename="POSCAR")
        ratio = _min_covalent_distance_ratio(s1)
        assert ratio < MIN_COVALENT_DISTANCE_RATIO
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        s2 = Structure.from_file("POSCAR")
        vol_ratio = s2.volume / s1.volume
        assert 1 < vol_ratio <= (1 + MAX_CLOSE_CONTACT_STRAIN) ** 3 + 1e-6
        if capped:
            assert vol_ratio == pytest.approx((1 + MAX_CLOSE_CONTACT_STRAIN) ** 3)
        else:
            assert vol_ratio == pytest.approx((MIN_COVALENT_DISTANCE_RATIO / ratio) ** 3)
            assert _min_covalent_distance_ratio(s2) == pytest.approx(MIN_COVALENT_DISTANCE_RATIO)

    @pytest.mark.parametrize("isif", [None, 0, 2, 4, 5])
    def test_first_step_close_contact_fixed_cell(self, isif) -> None:
        """With a fixed volume (e.g. slabs at the default ISIF = 2), the cell is never changed and no
        zpotrf correction is made, so the error is unrecoverable."""
        shutil.copy("OSZICAR.empty", "OSZICAR")
        structure = Structure.from_file("POSCAR")
        coords = structure[2].coords.copy()
        coords[0] += 1.4
        structure.replace(4, "O", coords, coords_are_cartesian=True)
        structure.to(filename="POSCAR")
        incar = Incar.from_file("INCAR")
        del incar["ISIF"]
        incar["ISYM"] = 2
        if isif is not None:
            incar["ISIF"] = isif
        incar.write_file("INCAR")
        for fname in ("CHGCAR", "TAUCAR", "WAVECAR"):
            Path(fname).write_text("dummy")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        with pytest.warns(UserWarning, match="ISIF does not allow volume changes"):
            dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        assert dct["actions"] == []
        assert Structure.from_file("POSCAR") == structure
        assert Incar.from_file("INCAR") == incar
        assert os.path.isfile("CHGCAR")
        assert os.path.isfile("TAUCAR")
        assert os.path.isfile("WAVECAR")

    @pytest.mark.parametrize(("oszicar", "close_contact"), [("OSZICAR.empty", True), ("OSZICAR.one_step", False)])
    def test_delete_chgcar_wavecar(self, oszicar, close_contact) -> None:
        """CHGCAR/TAUCAR/WAVECAR are deleted only when the structure is changed."""
        shutil.copy(oszicar, "OSZICAR")
        if close_contact:
            structure = Structure.from_file("POSCAR")
            coords = structure[2].coords.copy()
            coords[0] += 1.4
            structure.replace(4, "O", coords, coords_are_cartesian=True)
            structure.to(filename="POSCAR")
        for fname in ("CHGCAR", "TAUCAR", "WAVECAR"):
            Path(fname).write_text("dummy")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        handler.correct()
        assert os.path.isfile("CHGCAR") is not close_contact
        assert os.path.isfile("TAUCAR") is not close_contact
        assert os.path.isfile("WAVECAR") is not close_contact

    def test_static_run_unrecoverable(self) -> None:
        """Static run with symmetry already off: nothing to change, so no actions (unrecoverable)."""
        shutil.copy("OSZICAR.empty", "OSZICAR")
        incar = Incar.from_file("INCAR")
        incar.update({"NSW": 0, "ISYM": 0})
        incar.write_file("INCAR")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        assert handler.correct()["actions"] == []

    def test_no_delete_chgcar_wavecar_high_icharg(self) -> None:
        shutil.copy("OSZICAR.empty", "OSZICAR")
        structure = Structure.from_file("POSCAR")
        coords = structure[2].coords.copy()
        coords[0] += 1.4
        structure.replace(4, "O", coords, coords_are_cartesian=True)
        structure.to(filename="POSCAR")
        incar = Incar.from_file("INCAR")
        incar["ICHARG"] = 11
        incar.write_file("INCAR")
        for fname in ("CHGCAR", "TAUCAR", "WAVECAR"):
            Path(fname).write_text("dummy")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        dct = handler.correct()
        assert not any("file" in a for a in dct["actions"])
        assert os.path.isfile("CHGCAR")
        assert os.path.isfile("TAUCAR")
        assert os.path.isfile("WAVECAR")

    def test_potim_correction(self) -> None:
        shutil.copy("OSZICAR.one_step", "OSZICAR")
        s1 = Structure.from_file("POSCAR")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        s2 = Structure.from_file("POSCAR")
        assert s2.volume == pytest.approx(s1.volume)
        assert s1.volume == pytest.approx(64.3462)
        assert Incar.from_file("INCAR")["POTIM"] == pytest.approx(0.25)

    def test_static_run_correction(self) -> None:
        shutil.copy("OSZICAR.empty", "OSZICAR")
        s1 = Structure.from_file("POSCAR")
        incar = Incar.from_file("INCAR")

        # Test for NSW 0
        incar.update({"NSW": 0})
        incar.write_file("INCAR")
        handler = VaspErrorHandler("vasp.out")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        s2 = Structure.from_file("POSCAR")
        assert s2.volume == pytest.approx(s1.volume)
        assert s2.volume == pytest.approx(64.346221)
        assert Incar.from_file("INCAR")["ISYM"] == 0


class ZpotrfErrorHandlerSmallTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(
            self.tmp_path,
            "zpotrf_small/INCAR",
            "zpotrf_small/POSCAR",
            "zpotrf_small/OSZICAR.empty",
            "zpotrf_small/vasp.out",
        )

    def test_small(self) -> None:
        handler = VaspErrorHandler("vasp.out")
        shutil.copy("OSZICAR.empty", "OSZICAR")
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["zpotrf"]
        assert dct["actions"] == [
            {"dict": "INCAR", "action": {"_set": {"NCORE": 1}}},
            {"dict": "INCAR", "action": {"_unset": {"NPAR": 1}}},
        ]


class WalltimeHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        shutil.copytree(f"{TEST_FILES}/postprocess", self.tmp_path, dirs_exist_ok=True)
        os.chdir(self.tmp_path)
        os.environ.pop("CUSTODIAN_WALLTIME_START", None)

    def test_walltime_start(self) -> None:
        # checks the walltime handlers starttime initialization
        handler = WalltimeHandler(wall_time=3600)
        new_starttime = handler.start_time
        assert os.environ.get("CUSTODIAN_WALLTIME_START") == new_starttime.strftime("%a %b %d %H:%M:%S UTC %Y")
        # Test that walltime persists if new handler is created
        handler = WalltimeHandler(wall_time=3600)
        assert os.environ.get("CUSTODIAN_WALLTIME_START") == new_starttime.strftime("%a %b %d %H:%M:%S UTC %Y")

    def test_check_and_correct(self) -> None:
        # Try a 1 hr wall time with a 2 min buffer
        handler = WalltimeHandler(wall_time=3600, buffer_time=120)
        assert not handler.check()

        # This makes sure the check returns True when the time left is less
        # than the buffer time.
        handler.start_time = dt.datetime.now() - dt.timedelta(minutes=59)
        assert handler.check()

        # This makes sure the check returns True when the time left is less
        # than 3 x the average time per ionic step. We have a 62 min wall
        # time, a very short buffer time, but the start time was 62 mins ago
        handler = WalltimeHandler(wall_time=3720, buffer_time=10)
        handler.start_time = dt.datetime.now() - dt.timedelta(minutes=62)
        assert handler.check()

        # Test that the STOPCAR is written correctly.
        handler.correct()
        with open("STOPCAR") as file:
            content = file.read()
            assert content == "LSTOP = .TRUE."
        os.remove("STOPCAR")

        handler = WalltimeHandler(wall_time=3600, buffer_time=120, electronic_step_stop=True)

        assert not handler.check()
        handler.start_time = dt.datetime.now() - dt.timedelta(minutes=59)
        assert handler.check()

        handler.correct()
        with open("STOPCAR") as file:
            content = file.read()
            assert content == "LABORT = .TRUE."
        os.remove("STOPCAR")

    def test_check_with_malformed_outcar(self, tmp_path: Path) -> None:
        """Test that WalltimeHandler.check() returns False on malformed OUTCAR.

        This can happen when VASP is mid-write and the file contains incomplete
        data like a standalone '-' instead of a float. See
        https://github.com/materialsproject/pymatgen/issues/2251
        """
        os.chdir(tmp_path)

        # Create a malformed OUTCAR that would cause parsing to fail
        with open("OUTCAR", "w") as file:
            file.write("Free energy of the ion-electron system (eV)\n")
            file.write("  alpha Z        PSCENC =         -\n")  # incomplete value

        handler = WalltimeHandler(wall_time=3600, buffer_time=120)
        # Should return False (not crash) when OUTCAR parsing fails
        assert handler.check() is False

    @classmethod
    def tearDown(cls) -> None:
        os.environ.pop("CUSTODIAN_WALLTIME_START", None)
        os.chdir(CWD)


class PositiveEnergyHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "positive_energy/INCAR", "positive_energy/POSCAR", "positive_energy/OSZICAR")

    def test_check_correct(self) -> None:
        handler = PositiveEnergyErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["Positive energy"]

        assert os.path.isfile("error.1.tar.gz")
        with tarfile.open("error.1.tar.gz", "r:gz") as tar:
            assert len(tar.getmembers()) > 0

        incar = Incar.from_file("INCAR")

        assert incar["ALGO"] == "Normal"


class PotimHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "potim/INCAR", "potim/POSCAR", "potim/OSZICAR")

    def test_check_correct(self) -> None:
        incar = Incar.from_file("INCAR")
        original_potim = incar["POTIM"]

        handler = PotimErrorHandler()
        assert handler.check()
        dct = handler.correct()
        assert dct["errors"] == ["POTIM"]

        assert os.path.isfile("error.1.tar.gz")

        incar = Incar.from_file("INCAR")
        new_potim = incar["POTIM"]

        assert original_potim == new_potim
        assert incar["IBRION"] == 2


class LrfCommHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "lrf_comm/INCAR", "lrf_comm/OUTCAR", "lrf_comm/std_err.txt")

    def test_lrf_comm(self) -> None:
        handler = LrfCommutatorHandler("std_err.txt")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["lrf_comm"]
        vi = VaspInput.from_directory(".")
        assert vi["INCAR"]["LPEAD"] is True


@pytest.mark.parametrize(
    ("ispin", "occupancies", "lpead"),
    [
        pytest.param(2, [1.0, 1.0, 0.0], True, id="insulator-spin"),
        pytest.param(1, [2.0, 2.0, 0.0], True, id="insulator-nonspin"),
        pytest.param(2, [1.0, 0.42, 0.0], False, id="metal-spin"),
        pytest.param(1, [2.0, 0.84, 0.0], False, id="metal-nonspin"),
    ],
)
def test_lrf_comm_skips_metals(tmp_path, ispin, occupancies, lpead) -> None:
    """LPEAD is not supported for metals, which show up as partial occupancies."""
    for name in ("KPOINTS", "POSCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    Incar({"LEPSILON": True}).write_file(tmp_path / "INCAR")
    (tmp_path / "std_err.txt").write_text("LRF_COMMUTATOR internal error\n")
    rows = "".join(f"      {i}      -3.1{i}00      {occ:.5f}\n" for i, occ in enumerate(occupancies, 1))
    # The other lines are the minimum pymatgen needs to parse an OUTCAR.
    header = [f"ISPIN  = {ispin}", "number of bands    NBANDS= 3", "total plane-waves  NPLWV = 1000", "IBRION = -1"]
    (tmp_path / "OUTCAR").write_text("\n".join(header) + f"\n  band No.  band energies     occupation \n{rows}\n")
    handler = LrfCommutatorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == ([{"dict": "INCAR", "action": {"_set": {"LPEAD": True}}}] if lpead else [])


class KpointsTransHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(
            self.tmp_path, "INCAR", "KPOINTS", "std_err.txt.kpoints_trans", "std_err.txt.kpoints_trans_vasp6"
        )

    def test_kpoints_trans(self) -> None:
        handler = StdErrHandler("std_err.txt.kpoints_trans")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["kpoints_trans"]
        assert dct["actions"] == [{"action": {"_set": {"ISYM": 0}}, "dict": "INCAR"}]

        assert handler.check() is True
        dct = handler.correct()
        assert dct["actions"] == []  # unrecoverable once symmetry is off

        incar = Incar.from_file("INCAR")
        assert incar["ENCUT"] == 520  # ENCUT is never changed
        assert incar["ISYM"] == 0
        kpoints = Kpoints.from_file("KPOINTS")
        assert kpoints.style == Kpoints.supported_modes.Monkhorst
        assert tuple(kpoints.kpts[0]) == (8, 2, 2)

    def test_kpoints_trans_vasp6(self) -> None:
        # VASP 6 boxes this error and wraps it over two lines
        handler = StdErrHandler("std_err.txt.kpoints_trans_vasp6")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["kpoints_trans"]
        assert dct["actions"] == [{"action": {"_set": {"ISYM": 0}}, "dict": "INCAR"}]

    def test_no_kpoints_trans(self) -> None:
        with open("std_err.txt", "w") as file:
            file.write("| internal error in: mkpoints.F at line: 123 |\n| internal error in SET_CORE_WF |\n")
        assert StdErrHandler().check() is False


GRAD_NOT_ORTH = "| EDWAV: internal error, the gradient is not orthogonal 2 1 -8.611e-4 |\n"


@pytest.mark.parametrize("algo", ["All", "Conjugate", "Damped", "Normal"])
@pytest.mark.parametrize("functional", [{}, {"METAGGA": "SCAN"}, {"LHFCALC": True}])
def test_stderr_gradient_not_orthogonal(tmp_path, algo, functional) -> None:
    """Without algo_tet: the ALGO fallback (for All/Damped), then more NBANDS, then give up."""
    Incar({"ALGO": algo, "NBANDS": 40, **functional}).write_file(tmp_path / "INCAR")
    stderr = tmp_path / "std_err.txt"
    stderr.write_text(GRAD_NOT_ORTH)
    handler = StdErrHandler()
    expected = [
        [{"dict": "INCAR", "action": {"_set": {"NBANDS": 44}}}],
        [],
    ]
    if algo != "Normal":
        expected.insert(0, [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}])
    for actions in expected:
        assert handler.check(directory=tmp_path)
        with pytest.warns(UserWarning, match="TAUCAR"):
            result = handler.correct(directory=tmp_path)
        assert result["errors"] == ["grad_not_orth"]
        assert result["actions"] == actions
    incar = Incar.from_file(tmp_path / "INCAR")
    assert (incar["NBANDS"], incar["ALGO"]) == (44, "Normal")
    with tarfile.open(tmp_path / "error.1.tar.gz") as backup:
        assert "error.1/std_err.txt" in backup.getnames()

    # Unrecoverable: no further changes, even if ALGO was switched back by another handler.
    Incar({**incar, "ALGO": algo}).write_file(tmp_path / "INCAR")
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="TAUCAR"):
        assert handler.correct(directory=tmp_path)["actions"] == []

    stderr.write_text("")
    assert not handler.check(directory=tmp_path)
    assert handler.errors == set()


def test_stderr_gradient_not_orthogonal_nbands_from_outcar(tmp_path) -> None:
    """NBANDS is read from the OUTCAR when it is not set in the INCAR."""
    Incar({"ALGO": "Normal"}).write_file(tmp_path / "INCAR")
    shutil.copy(f"{TEST_FILES}/OUTCAR_auto_nbands", tmp_path / "OUTCAR")
    (tmp_path / "std_err.txt").write_text(GRAD_NOT_ORTH)
    handler = StdErrHandler()
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="AOCC"):
        result = handler.correct(directory=tmp_path)
    assert result["actions"] == [{"dict": "INCAR", "action": {"_set": {"NBANDS": 70}}}]


def test_gradient_not_orthogonal_without_nbands(tmp_path) -> None:
    """If NBANDS cannot be determined, only the ALGO fallback is available (at most twice), then give up."""
    Incar({"ALGO": "All"}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(GRAD_NOT_ORTH)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="Intel-compiled VASP on AMD"):
        result = handler.correct(directory=tmp_path)
    assert result["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]
    assert handler.error_count["grad_not_orth"] == 1

    Incar({"ALGO": "All"}).write_file(tmp_path / "INCAR")
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="TAUCAR"):
        result = handler.correct(directory=tmp_path)
    assert result["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]

    Incar({"ALGO": "All"}).write_file(tmp_path / "INCAR")
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="TAUCAR"):
        assert handler.correct(directory=tmp_path)["actions"] == []


class OutOfMemoryHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "INCAR", "std_err.txt.oom")

    def test_oom(self) -> None:
        vi = VaspInput.from_directory(".")

        VaspModder(vi=vi).apply_actions([{"dict": "INCAR", "action": {"_set": {"KPAR": 4}}}])
        handler = StdErrHandler("std_err.txt.oom")
        assert handler.check() is True
        dct = handler.correct()
        assert dct["errors"] == ["out_of_memory"]
        assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"KPAR": 2}}}]


class DriftErrorHandlerTest(MatSciTest):
    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, "INCAR", "drift/OUTCAR", "drift/CONTCAR")

    def test_check(self) -> None:
        handler = DriftErrorHandler(max_drift=0.05, to_average=11)
        assert not handler.check()

        handler = DriftErrorHandler(max_drift=0.05)
        assert not handler.check()

        handler = DriftErrorHandler(max_drift=0.0001)
        assert not handler.check()

        incar = Incar.from_file("INCAR")
        incar["EDIFFG"] = -0.01
        incar.write_file("INCAR")

        handler = DriftErrorHandler(max_drift=0.0001)
        assert handler.check()

        handler = DriftErrorHandler()
        handler.check()
        assert handler.max_drift is None
        assert handler.curr_max_drift == 0.01

    def test_check_max_drift_follows_ediffg(self) -> None:
        # max_drift derived from EDIFFG must be recomputed for each job, not frozen at the first one
        incar = Incar.from_file("INCAR")
        incar["EDIFFG"] = -0.001
        incar.write_file("INCAR")
        handler = DriftErrorHandler()
        assert handler.check()
        assert handler.curr_max_drift == 0.001

        incar["EDIFFG"] = -0.01
        incar.write_file("INCAR")
        assert not handler.check()
        assert handler.curr_max_drift == 0.01
        assert handler.max_drift is None

    def test_correct(self) -> None:
        incar = Incar.from_file("INCAR")
        incar["EDIFFG"] = -0.01
        incar.write_file("INCAR")
        handler = DriftErrorHandler(max_drift=0.0001)
        assert handler.check()

        # PREC unset (Normal) -> Accurate
        dct = handler.correct()
        assert len(dct["errors"]) == 1
        assert dct["errors"][0].startswith("Excessive drift ")
        assert dct["errors"][0].endswith(" > 0.0001")
        assert {"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}} in dct["actions"]
        incar = Incar.from_file("INCAR")
        assert incar["PREC"] == "Accurate"
        assert "ENAUG" not in incar

        # PREC = Accurate -> nothing left to try; ADDGRID and ENCUT are never changed
        dct = handler.correct()
        assert dct["actions"] is None
        assert len(dct["errors"]) == 1
        incar = Incar.from_file("INCAR")
        assert "ADDGRID" not in incar
        assert incar["ENCUT"] == 520

    @pytest.mark.parametrize("prec", ["high", "Medium", "Low", "Normal"])
    def test_correct_prec_to_accurate(self, prec) -> None:
        incar = Incar.from_file("INCAR")
        incar["PREC"] = prec
        incar.write_file("INCAR")
        handler = DriftErrorHandler(max_drift=0.0001)
        handler.correct()
        incar = Incar.from_file("INCAR")
        assert incar["PREC"] == "Accurate"
        assert "ENAUG" not in incar

    @pytest.mark.parametrize("prec", ["Accurate", "accurate"])
    def test_correct_accurate_unrecoverable(self, prec) -> None:
        incar = Incar.from_file("INCAR")
        incar["PREC"] = prec
        incar.write_file("INCAR")
        handler = DriftErrorHandler(max_drift=0.0001)
        dct = handler.correct()
        assert dct["actions"] is None
        assert Incar.from_file("INCAR") == incar
        assert not (self.tmp_path / "POSCAR").exists()
        assert not glob(f"{self.tmp_path}/error.*.tar.gz")

    def test_enaug_multiply_deprecated(self) -> None:
        with pytest.warns(DeprecationWarning, match="enaug_multiply"):
            DriftErrorHandler(enaug_multiply=3)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            handler = DriftErrorHandler(enaug_multiply=2)
        assert DriftErrorHandler.from_dict(handler.as_dict()).enaug_multiply == 2


class NonConvergingErrorHandlerTest(MatSciTest):
    n_ionic_steps: int = 3

    @pytest.fixture(autouse=True)
    def _setup(self, _tmp_dir) -> None:
        copy_tmp_files(self.tmp_path, *glob("nonconv/*", root_dir=TEST_FILES))

    def test_check(self) -> None:
        # calculation has four ionic steps which each hit NELM = 10
        handler = NonConvergingErrorHandler(nionic_steps=self.n_ionic_steps)
        assert handler.check()

        # increase NELM to avoid NonConvergingErrorHandler
        incar = Incar.from_file("INCAR")
        incar["NELM"] = 15
        incar.write_file("INCAR")
        assert not handler.check()

    def test_correct(self) -> None:
        original_incar = Incar.from_file("INCAR")

        handler = NonConvergingErrorHandler(nionic_steps=self.n_ionic_steps)
        handler.check()

        # INCAR has ALGO = Fast, so first correction --> Normal
        handler.correct()
        incar = Incar.from_file("INCAR")
        assert incar["ALGO"].lower() == "normal"

        # because ISMEAR = -5, skip ALGO = all and use linear mixing (ISPIN = 2)
        post_all_corrections = {
            "ALGO": "Normal",
            "AMIX": 0.2,
            "BMIX": 0.0001,
            "AMIX_MAG": 0.8,
            "BMIX_MAG": 0.0001,
            "ICHARG": 2,
        }
        handler.correct()
        incar = Incar.from_file("INCAR")
        assert all(value == incar[key] for key, value in post_all_corrections.items())

        # linear mixing is the last resort
        assert handler.correct()["actions"] is None

        # now replace ISMEAR --> 0, ALGO --> VeryFast to get ladder
        incar = Incar(original_incar)  # incar.copy() returns dict
        incar.update({"ISMEAR": 0, "ALGO": "veryfast"})
        incar.write_file("INCAR")

        algo_ladder = ("fast", "normal", "all")
        for algo in algo_ladder:
            handler.correct()
            incar = Incar.from_file("INCAR")
            assert incar["ALGO"].lower() == algo

        # now test meta-GGA and hybrid, should go directly from ALGO = fast to all
        for updates in ({"METAGGA": "SCAN", "ISMEAR": 0}, {"LHFCALC": True, "GGA": "PE", "ISMEAR": 0}):
            incar = Incar(original_incar)  # incar.copy() returns dict
            incar.update(updates)
            incar.write_file("INCAR")
            handler.correct()

            incar = Incar.from_file("INCAR")
            assert incar["ALGO"].lower() == "all"

    def test_as_from_dict(self) -> None:
        handler = NonConvergingErrorHandler("OSZICAR_random")
        h2 = NonConvergingErrorHandler.from_dict(handler.as_dict())
        assert isinstance(h2, NonConvergingErrorHandler)
        assert h2.output_filename == "OSZICAR_random"


@pytest.mark.parametrize(
    ("initial", "chgcar", "expected"),
    [
        ({}, b"charge density", {"ICHARG": 1}),
        ({"ICHARG": 0}, b"charge density", {"ICHARG": 1}),
        ({"ICHARG": 2}, b"charge density", {"ICHARG": 1}),
        ({"ICHARG": 11}, b"charge density", {"ICHARG": 11}),
        ({"ICHARG": 5}, b"charge density", {"ICHARG": 5}),
        ({"ICHARG": 2}, b"", {"ICHARG": 2}),
        ({}, None, {}),
    ],
)
def test_coef_chgcar_restart(tmp_path, initial, chgcar, expected) -> None:
    Incar(initial).write_file(tmp_path / "INCAR")
    shutil.copy(f"{TEST_FILES}/vasp6.coef", tmp_path / "vasp.out")
    (tmp_path / "WAVECAR").touch()
    if chgcar is not None:
        (tmp_path / "CHGCAR").write_bytes(chgcar)

    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["errors"] == ["coef"]
    assert not (tmp_path / "WAVECAR").exists()
    assert Incar.from_file(tmp_path / "INCAR") == expected
    if chgcar is not None:
        assert (tmp_path / "CHGCAR").read_bytes() == chgcar


@pytest.mark.parametrize(
    ("initial", "chgcar", "taucar", "restart"),
    [
        ({"METAGGA": "R2SCAN"}, b"charge density", b"kinetic energy density", True),
        ({"METAGGA": "R2SCAN", "ICHARG": 2}, b"charge density", b"kinetic energy density", True),
        ({"METAGGA": "R2SCAN"}, b"charge density", None, False),
        ({"METAGGA": "R2SCAN"}, b"charge density", b"", False),
        ({"METAGGA": "R2SCAN"}, None, b"kinetic energy density", False),
        ({"METAGGA": "R2SCAN"}, b"", b"kinetic energy density", False),
        ({"METAGGA": "R2SCAN", "ICHARG": 11}, b"charge density", b"kinetic energy density", False),
        ({"METAGGA": "None"}, b"charge density", None, True),
    ],
)
def test_coef_taucar_restart(tmp_path, initial, chgcar, taucar, restart) -> None:
    Incar(initial).write_file(tmp_path / "INCAR")
    initial_incar = Incar.from_file(tmp_path / "INCAR")
    shutil.copy(f"{TEST_FILES}/vasp6.coef", tmp_path / "vasp.out")
    (tmp_path / "WAVECAR").touch()
    for fname, content in (("CHGCAR", chgcar), ("TAUCAR", taucar)):
        if content is not None:
            (tmp_path / fname).write_bytes(content)

    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["errors"] == ["coef"]
    assert not (tmp_path / "WAVECAR").exists()
    incar = Incar.from_file(tmp_path / "INCAR")
    if restart:
        assert incar["ICHARG"] == 1
    else:
        assert incar == initial_incar
    for fname, content in (("CHGCAR", chgcar), ("TAUCAR", taucar)):
        if content is not None:
            assert (tmp_path / fname).read_bytes() == content


KPOINTS_TRANS_MSG = "internal error in GENERATE_KPOINTS_TRANS: number of G-vector changed in star\n"
MESH_SYMMETRY_MSG = "Reciprocal lattice and k-lattice belong to different class of lattices.\n"


def test_kpoints_trans_kspacing(tmp_path) -> None:
    """kpoints_trans with KSPACING (no KPOINTS file) also goes to ISYM = 0."""
    Incar({"KSPACING": 0.3}).write_file(tmp_path / "INCAR")
    (tmp_path / "std_err.txt").write_text(KPOINTS_TRANS_MSG)
    handler = StdErrHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct == {"errors": ["kpoints_trans"], "actions": [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]}
    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == []


@pytest.mark.parametrize("encut", [None, 450])
@pytest.mark.parametrize("isym", [0, -1])
def test_kpoints_trans_symmetry_off(tmp_path, isym, encut) -> None:
    """With symmetry already off, kpoints_trans is unrecoverable; ENCUT and KPOINTS are never touched."""
    incar = Incar({"ISYM": isym} if encut is None else {"ISYM": isym, "ENCUT": encut})
    incar.write_file(tmp_path / "INCAR")
    Kpoints.monkhorst_automatic((8, 8, 1)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "std_err.txt").write_text(KPOINTS_TRANS_MSG)
    handler = StdErrHandler()
    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == []
    assert tuple(Kpoints.from_file(tmp_path / "KPOINTS").kpts[0]) == (8, 8, 1)
    assert Incar.from_file(tmp_path / "INCAR") == incar


def test_mesh_symmetry_slab_mp_to_gamma(tmp_path) -> None:
    """A slab-like 8x8x1 MP mesh becomes Gamma 8x8x1, not a uniform 4x4x4 mesh."""
    Incar({"ISYM": 2}).write_file(tmp_path / "INCAR")
    Kpoints.monkhorst_automatic((8, 8, 1)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    handler = MeshSymmetryErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}}]
    kpoints = Kpoints.from_file(tmp_path / "KPOINTS")
    assert kpoints.style == Kpoints.supported_modes.Gamma
    assert tuple(kpoints.kpts[0]) == (8, 8, 1)
    assert Incar.from_file(tmp_path / "INCAR")["ISYM"] == 2


def test_mesh_symmetry_gamma_to_isym0(tmp_path) -> None:
    """An already Gamma-centred mesh is kept and symmetry is switched off instead."""
    Incar({"ISYM": 2}).write_file(tmp_path / "INCAR")
    Kpoints.gamma_automatic((8, 8, 1)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    handler = MeshSymmetryErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
    assert Incar.from_file(tmp_path / "INCAR")["ISYM"] == 0
    assert tuple(Kpoints.from_file(tmp_path / "KPOINTS").kpts[0]) == (8, 8, 1)
    assert not handler.check(directory=tmp_path)


def test_mesh_symmetry_isym_off_no_action(tmp_path) -> None:
    """With a Gamma mesh and symmetry already off there is nothing left to change."""
    Incar({"ISYM": 0}).write_file(tmp_path / "INCAR")
    Kpoints.gamma_automatic((8, 8, 1)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    assert MeshSymmetryErrorHandler().correct(directory=tmp_path)["actions"] is None


def test_mesh_symmetry_line_mode(tmp_path) -> None:
    """Explicit k-point lists are left alone; symmetry is switched off instead."""
    Incar({"ISYM": 2}).write_file(tmp_path / "INCAR")
    Kpoints.automatic_linemode(2, HighSymmKpath(Structure.from_file(f"{TEST_FILES}/POSCAR"))).write_file(
        tmp_path / "KPOINTS"
    )
    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    handler = MeshSymmetryErrorHandler()
    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
    assert Kpoints.from_file(tmp_path / "KPOINTS").style == Kpoints.supported_modes.Line_mode


@pytest.mark.parametrize(
    ("functional", "expected_algo"),
    [({}, "Fast"), ({"METAGGA": "R2scan"}, "Normal"), ({"LHFCALC": True}, "Normal")],
)
def test_algo_tet_with_grad_not_orth(tmp_path, functional, expected_algo) -> None:
    """algo_tet and grad_not_orth must agree on the fallback ALGO; no ALGO = Fast for meta-GGAs/hybrids."""
    Incar({"ALGO": "All", "ISMEAR": -5, **functional}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(
        "ALGO=A and IALGO=5X tend to fail with the tetrahedron method\n"
        "EDWAV: internal error, the gradient is not orthogonal\n"
    )
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    assert handler.errors == {"algo_tet", "grad_not_orth"}
    dct = handler.correct(directory=tmp_path)
    assert {a["action"]["_set"]["ALGO"] for a in dct["actions"]} == {expected_algo}
    assert Incar.from_file(tmp_path / "INCAR")["ALGO"] == expected_algo


def test_algo_tet_with_grad_not_orth_keeps_nbands_ladder(tmp_path) -> None:
    """A co-occurring algo_tet only changes ALGO and does not consume the NBANDS step."""
    Incar({"ALGO": "All", "ISMEAR": -5, "NBANDS": 20}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("ALGO=A and IALGO=5X tend to fail with the tetrahedron method\n" + GRAD_NOT_ORTH)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Fast"}}}] * 2
    assert handler.error_count["grad_not_orth"] == 0

    (tmp_path / "vasp.out").write_text(GRAD_NOT_ORTH)
    assert handler.check(directory=tmp_path)
    assert handler.errors == {"grad_not_orth"}
    with pytest.warns(UserWarning, match="TAUCAR"):
        dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"NBANDS": 22}}}]


def test_brmix_kspacing_ladder(tmp_path) -> None:
    """With KSPACING, KGAMMA is set once and the ladder then advances to ISYM = 0."""
    Incar({"KSPACING": 0.3, "KGAMMA": False}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("BRMIX: very serious problems\n")
    handler = VaspErrorHandler()
    handler.error_count["brmix"] = 2
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"KGAMMA": True}}}]
    assert handler.error_count["brmix"] == 3

    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert {"dict": "INCAR", "action": {"_set": {"ISYM": 0}}} in dct["actions"]
    assert {"dict": "INCAR", "action": {"_set": {"KGAMMA": True}}} not in dct["actions"]
    assert handler.error_count["brmix"] == 4


def test_brmix_no_outcar_skips_rerun(tmp_path) -> None:
    """Without a valid OUTCAR the ISTART = 1 rerun is skipped (does not rely on assert)."""
    Incar({"ISMEAR": 0}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("BRMIX: very serious problems\n")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"AMIX": 0.2, "BMIX": 0.0001}}}]


def _write_vasprun(src: str, dest: Path, algo: str) -> None:
    with zopen(zpath(f"{TEST_FILES}/unconverged/{src}"), mode="rt", encoding="utf-8") as file:
        text = file.read()
    text = re.sub(r'(<i type="string" name="ALGO">)\s*\w+', rf"\1 {algo}", text, count=1)
    dest.write_text(text)


def test_unconverged_metagga_already_all(tmp_path) -> None:
    """A meta-GGA already on ALGO = All moves on to the mixing fallback instead of re-setting ALGO = All."""
    _write_vasprun("vasprun.xml.electronic_metagga_fast", tmp_path / "vasprun.xml", "All")
    handler = UnconvergedErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"]
    assert all(a["action"]["_set"].get("ALGO") != "All" for a in dct["actions"])


def test_unconverged_metagga_unset_ismear(tmp_path, monkeypatch) -> None:
    """ISMEAR defaults to 1, so a meta-GGA run that leaves it unset goes straight to ALGO = All."""
    for name in ("KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    incar = Incar({"METAGGA": "R2SCAN", "ALGO": "Fast"})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(
        incar=incar,
        converged=False,
        converged_electronic=False,
        final_structure=Structure.from_file(tmp_path / "POSCAR"),
    )
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "All", "ISEARCH": 1}}}]


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"IBRION": 2}, 1),
        ({"IBRION": 0}, 0),  # molecular dynamics
        ({"IBRION": 44}, 44),  # improved dimer search
        ({"IBRION": 3, "IOPT": 7, "POTIM": 0}, 3),  # VTST optimizer
    ],
)
def test_unconverged_ionic_optimizer(tmp_path, monkeypatch, tags, expected) -> None:
    """An unconverged relaxation restarts with IBRION = 1, unless another method is doing the work."""
    for name in ("INCAR", "KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    shutil.copy(tmp_path / "POSCAR", tmp_path / "CONTCAR")
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update(tags | {"NSW": 2})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(incar=incar, converged=False, converged_electronic=True, converged_ionic=False)
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert {"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}} in dct["actions"]
    assert Incar.from_file(tmp_path / "INCAR")["IBRION"] == expected


def test_unconverged_irc_is_not_continued(tmp_path, monkeypatch) -> None:
    """An IRC run starts at the transition state, so it is neither minimized nor continued from CONTCAR."""
    for name in ("KPOINTS", "POSCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    shutil.copy(tmp_path / "POSCAR", tmp_path / "CONTCAR")
    Incar({"IBRION": 40, "NSW": 2}).write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(incar={}, converged=False, converged_electronic=True, converged_ionic=False)
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    assert UnconvergedErrorHandler().correct(directory=str(tmp_path)) == {"errors": ["Unconverged"], "actions": None}


@pytest.mark.parametrize("vtst_fixes", [False, True])
@pytest.mark.parametrize("ibrion", [40, 44])
def test_zbrent_keeps_transition_state_search(tmp_path, ibrion, vtst_fixes) -> None:
    """Repeated ZBRENT errors never move an IRC or dimer run to another optimizer."""
    _setup_error_run(tmp_path, {"IBRION": ibrion, "NSW": 50}, "ZBRENT: fatal internal in")
    handler = VaspErrorHandler(vtst_fixes=vtst_fixes)
    for _ in range(2):
        (tmp_path / "vasp.out").write_text("ZBRENT: fatal internal in\n")
        assert handler.check(directory=tmp_path)
        handler.correct(directory=tmp_path)
    incar = Incar.from_file(tmp_path / "INCAR")
    assert incar["IBRION"] == ibrion
    assert "IOPT" not in incar


def test_unconverged_hybrid_damped_no_ping_pong(tmp_path) -> None:
    """A hybrid already on ALGO = Damped must not be switched back to ALGO = All."""
    _write_vasprun("vasprun.xml.electronic_hybrid_all", tmp_path / "vasprun.xml", "Damped")
    handler = UnconvergedErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert all(a["action"]["_set"].get("ALGO") != "All" for a in dct["actions"] or [])


@pytest.mark.parametrize("algo", ["Normal", "Fast"])
def test_potential_only_functional_never_gets_algo_all(tmp_path, monkeypatch, algo) -> None:
    """MBJ has no energy functional, so the direct optimizers are not usable."""
    for name in ("KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    incar = Incar({"METAGGA": "MBJ", "ALGO": algo, "ISMEAR": 0})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(
        incar=incar,
        converged=False,
        converged_electronic=False,
        final_structure=Structure.from_file(tmp_path / "POSCAR"),
    )
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"]
    assert all(a["action"]["_set"].get("ALGO") != "All" for a in dct["actions"])


@pytest.mark.parametrize(
    "message", ["Error EDDDAV: Call to ZHEGV failed", "ERROR EDDIAG: Call to routine ZHEEV failed!"]
)
def test_potential_only_functional_error_fixes(tmp_path, message) -> None:
    _setup_error_run(tmp_path, {"METAGGA": "MBJ", "ALGO": "Fast"}, message)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    actions = handler.correct(directory=tmp_path)["actions"]
    assert {"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}} in actions


@pytest.mark.parametrize("tags", [{"LHFCALC": True}, {"METAGGA": "R2SCAN"}], ids=["hybrid", "metagga"])
def test_no_algo_all_with_tetrahedron(tmp_path, monkeypatch, tags) -> None:
    """ALGO = All fails with tetrahedron smearing, so no handler may switch to it."""
    for name in ("KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    incar = Incar({"ISMEAR": -5, "ALGO": "Fast", **tags})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(
        incar=incar,
        converged=False,
        converged_electronic=False,
        final_structure=Structure.from_file(tmp_path / "POSCAR"),
    )
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]


def test_unconverged_hybrid_all_goes_to_damped(tmp_path, monkeypatch) -> None:
    for name in ("KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    incar = Incar({"ISMEAR": 0, "ALGO": "All", "LHFCALC": True})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(
        incar=incar,
        converged=False,
        converged_electronic=False,
        final_structure=Structure.from_file(tmp_path / "POSCAR"),
    )
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": "Damped", "TIME": 0.5}}}]


def test_edddav_no_algo_all_with_tetrahedron(tmp_path) -> None:
    _setup_error_run(tmp_path, {"ISMEAR": -5, "ALGO": "Fast"}, "Error EDDDAV: Call to ZHEGV failed")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    actions = handler.correct(directory=tmp_path)["actions"]
    assert {"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}} in actions


def test_potim_check_uses_directory(tmp_path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    shutil.copytree(f"{TEST_FILES}/potim", run_dir)
    monkeypatch.chdir(tmp_path)  # no POSCAR in cwd
    assert PotimErrorHandler().check(directory=str(run_dir))


@pytest.mark.parametrize("ibrion", [2, 44])
def test_potim_small_potim_keeps_optimizer(tmp_path, ibrion) -> None:
    """Only RMM-DIIS is swapped out; otherwise POTIM is halved and no run is moved to damped MD."""
    Incar({"IBRION": ibrion, "POTIM": 0.15}).write_file(tmp_path / "INCAR")
    for name in ("KPOINTS", "POSCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    dct = PotimErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"POTIM": 0.075}}}]


def test_nonconverging_hybrid_damped_not_switched_to_all(tmp_path) -> None:
    """NonConvergingErrorHandler must not move a hybrid from ALGO = Damped back to All."""
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"LHFCALC": True, "ALGO": "Damped", "ISMEAR": 0})
    incar.write_file(tmp_path / "INCAR")
    dct = NonConvergingErrorHandler(nionic_steps=3).correct(directory=str(tmp_path))
    assert all(a["action"]["_set"].get("ALGO") != "All" for a in dct["actions"] or [])


def test_brmix_gamma_mesh_not_switched_to_monkhorst(tmp_path) -> None:
    """A Gamma-centered mesh is kept; after linear mixing the ladder goes to ISYM = 0."""
    Incar({"ISMEAR": 0}).write_file(tmp_path / "INCAR")
    Kpoints.gamma_automatic((3, 3, 3)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "CHGCAR").touch()
    (tmp_path / "vasp.out").write_text("BRMIX: very serious problems\n")
    handler = VaspErrorHandler()
    handler.error_count["brmix"] = 2
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert all(action.get("dict") != "KPOINTS" for action in dct["actions"])
    assert {"dict": "INCAR", "action": {"_set": {"ISYM": 0}}} in dct["actions"]
    assert Kpoints.from_file(tmp_path / "KPOINTS").style == Kpoints.supported_modes.Gamma
    assert not (tmp_path / "CHGCAR").exists()


def test_brmix_linear_mixing_halves_small_amix(tmp_path) -> None:
    """Mixing amplitudes already at or below the recipe values are halved."""
    Incar({"ISPIN": 2, "AMIX": 0.1, "AMIX_MAG": 0.8}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("BRMIX: very serious problems\n")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [
        {"dict": "INCAR", "action": {"_set": {"AMIX": 0.05, "BMIX": 0.0001, "AMIX_MAG": 0.4, "BMIX_MAG": 0.0001}}}
    ]


@pytest.mark.parametrize(
    ("ispin", "expected_mag"), [(1, {}), (2, {"AMIX_MAG": 0.8, "BMIX_MAG": 0.0001})], ids=["ispin1", "ispin2"]
)
def test_nonconverging_linear_mixing(tmp_path, ispin, expected_mag) -> None:
    """Linear mixing per the VASP wiki; magnetic mixing parameters only for ISPIN = 2."""
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": "All", "ISMEAR": 0, "ISPIN": ispin})
    incar.write_file(tmp_path / "INCAR")
    dct = NonConvergingErrorHandler(nionic_steps=3).correct(directory=str(tmp_path))
    assert dct["actions"] == [
        {
            "dict": "INCAR",
            "action": {"_set": {"ALGO": "Normal", "AMIX": 0.2, "BMIX": 0.0001, **expected_mag, "ICHARG": 2}},
        }
    ]


def test_nonconverging_nscf_keeps_icharg(tmp_path) -> None:
    """ICHARG >= 10 (non-SCF) must not be reset to ICHARG = 2."""
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": "All", "ISMEAR": 0, "ICHARG": 11})
    incar.write_file(tmp_path / "INCAR")
    dct = NonConvergingErrorHandler(nionic_steps=3).correct(directory=str(tmp_path))
    assert dct["actions"]
    assert all("ICHARG" not in action["action"]["_set"] for action in dct["actions"])
    assert Incar.from_file(tmp_path / "INCAR")["ICHARG"] == 11


def test_potim_unrecoverable_when_damped_md_with_tiny_potim(tmp_path) -> None:
    """IBRION = 3 with POTIM < 0.1 has nothing left to try; inputs are left untouched."""
    shutil.copytree(f"{TEST_FILES}/potim", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"IBRION": 3, "POTIM": 0.05})
    incar.write_file(tmp_path / "INCAR")
    handler = PotimErrorHandler()
    assert handler.check(directory=str(tmp_path))
    dct = handler.correct(directory=str(tmp_path))
    assert dct == {"errors": ["POTIM"], "actions": None}
    assert Incar.from_file(tmp_path / "INCAR") == incar
    assert not glob(f"{tmp_path}/error.*.tar.gz")


def _setup_frozen_job(tmp_path: Path, incar_params: dict) -> Incar:
    for fname in ("INCAR", "KPOINTS", "POSCAR", "POTCAR"):
        shutil.copy(f"{TEST_FILES}/{fname}", tmp_path / fname)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": "Normal", **incar_params})
    incar.write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("")
    return incar


def test_frozen_job_restarts_from_contcar(tmp_path) -> None:
    """An ionic run that is not on ALGO = Fast restarts from CONTCAR to keep ionic progress."""
    incar = _setup_frozen_job(tmp_path, {"NSW": 10})
    contcar = Structure.from_file(tmp_path / "POSCAR")
    contcar.perturb(0.05)
    contcar.to(filename=str(tmp_path / "CONTCAR"), fmt="poscar")

    dct = FrozenJobErrorHandler().correct(directory=str(tmp_path))
    assert dct == {
        "errors": ["Frozen job"],
        "actions": [{"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}}],
    }
    assert (tmp_path / "POSCAR").read_text() == (tmp_path / "CONTCAR").read_text()
    assert Incar.from_file(tmp_path / "INCAR") == incar
    assert glob(f"{tmp_path}/error.*.tar.gz")


@pytest.mark.parametrize(("nsw", "write_contcar"), [(0, True), (10, False)])
def test_frozen_job_unrecoverable(tmp_path, nsw, write_contcar) -> None:
    """Static runs, or ionic runs without a valid CONTCAR, are unrecoverable once ALGO is not Fast."""
    incar = _setup_frozen_job(tmp_path, {"NSW": nsw})
    poscar = (tmp_path / "POSCAR").read_text()
    if write_contcar:
        shutil.copy(f"{TEST_FILES}/CONTCAR", tmp_path / "CONTCAR")

    dct = FrozenJobErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["Frozen job"], "actions": None}
    assert Incar.from_file(tmp_path / "INCAR") == incar
    assert (tmp_path / "POSCAR").read_text() == poscar
    assert not glob(f"{tmp_path}/error.*.tar.gz")


def test_frozen_job_fast_preserves_contcar(tmp_path) -> None:
    """Switching ALGO from Fast to Normal on an ionic run also keeps CONTCAR progress."""
    _setup_frozen_job(tmp_path, {"ALGO": "Fast", "NSW": 10})
    contcar = Structure.from_file(tmp_path / "POSCAR")
    contcar.perturb(0.05)
    contcar.to(filename=str(tmp_path / "CONTCAR"), fmt="poscar")

    dct = FrozenJobErrorHandler().correct(directory=str(tmp_path))
    assert dct == {
        "errors": ["Frozen job"],
        "actions": [
            {"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}},
            {"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}},
        ],
    }
    assert Incar.from_file(tmp_path / "INCAR")["ALGO"] == "Normal"
    assert (tmp_path / "POSCAR").read_text() == (tmp_path / "CONTCAR").read_text()


def test_frozen_job_unchanged_contcar_unrecoverable(tmp_path) -> None:
    """An ionic run with ALGO != Fast and CONTCAR identical to POSCAR does not loop."""
    incar = _setup_frozen_job(tmp_path, {"NSW": 10})
    shutil.copy(tmp_path / "POSCAR", tmp_path / "CONTCAR")

    dct = FrozenJobErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["Frozen job"], "actions": None}
    assert Incar.from_file(tmp_path / "INCAR") == incar
    assert not glob(f"{tmp_path}/error.*.tar.gz")


def test_frozen_job_hessian_does_not_copy_contcar(tmp_path) -> None:
    """Finite-difference and DFPT runs (IBRION 5-8) must not overwrite POSCAR from CONTCAR."""
    _setup_frozen_job(tmp_path, {"ALGO": "Fast", "NSW": 1, "IBRION": 5})
    contcar = Structure.from_file(tmp_path / "POSCAR")
    contcar.perturb(0.05)
    contcar.to(filename=str(tmp_path / "CONTCAR"), fmt="poscar")
    orig_poscar = (tmp_path / "POSCAR").read_text()

    dct = FrozenJobErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["Frozen job"], "actions": [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]}
    assert (tmp_path / "POSCAR").read_text() == orig_poscar


def test_frozen_job_check_monitored_outputs(tmp_path, monkeypatch) -> None:
    """Missing files do not raise, fresh OUTCAR/OSZICAR prevents false kills, and restart resets the window."""
    handler = FrozenJobErrorHandler(output_filename="OUTCAR", timeout=10)
    assert handler.check(directory=str(tmp_path)) is None

    now = 1_700_000_000.0
    stale = now - 20
    _setup_frozen_job(tmp_path, {"ALGO": "Fast", "NSW": 10})
    (tmp_path / "OUTCAR").write_text("")
    os.utime(tmp_path / "vasp.out", (stale, stale))
    os.utime(tmp_path / "OUTCAR", (now - 2, now - 2))
    monkeypatch.setattr(time, "time", lambda: now)

    assert handler.check(directory=str(tmp_path)) is None

    os.utime(tmp_path / "OUTCAR", (stale, stale))
    (tmp_path / "OSZICAR").write_text("")
    os.utime(tmp_path / "OSZICAR", (now - 1, now - 1))
    assert handler.check(directory=str(tmp_path)) is None

    os.utime(tmp_path / "OSZICAR", (stale, stale))
    assert handler.check(directory=str(tmp_path)) is True

    # After correct() restarts the job, stale files from the prior attempt get a full timeout window.
    handler.correct(directory=str(tmp_path))
    monkeypatch.setattr(time, "time", lambda: now + 5)
    assert handler.check(directory=str(tmp_path)) is None
    monkeypatch.setattr(time, "time", lambda: now + 11)
    assert handler.check(directory=str(tmp_path)) is True


def test_inv_rot_mat_ladder(tmp_path) -> None:
    """inv_rot_mat: MP -> Gamma mesh, then SYMPREC up to 1e-4, then ISYM = 0, then unrecoverable."""
    Incar({"ISMEAR": 0}).write_file(tmp_path / "INCAR")
    Kpoints.monkhorst_automatic((4, 4, 4)).write_file(tmp_path / "KPOINTS")
    (tmp_path / "vasp.out").write_text("rotation matrix was not found (increase SYMPREC)\n")
    handler = VaspErrorHandler()

    expected = [
        [{"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}}],
        [{"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-4}}}],
        [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}],
        [],
    ]
    for step, actions in enumerate(expected, start=1):
        assert handler.check(directory=tmp_path)
        assert handler.correct(directory=tmp_path)["actions"] == actions
        assert handler.error_count["inv_rot_mat"] == step
    assert Kpoints.from_file(tmp_path / "KPOINTS").style == Kpoints.supported_modes.Gamma
    incar = Incar.from_file(tmp_path / "INCAR")
    assert incar["SYMPREC"] == pytest.approx(1e-4)
    assert incar["ISYM"] == 0


@pytest.mark.parametrize(("symprec", "expected"), [(1e-6, 1e-5), (1e-5, 1e-4), (5e-5, 1e-4)])
def test_inv_rot_mat_kspacing_symprec(tmp_path, symprec, expected) -> None:
    """Without a KPOINTS file, inv_rot_mat goes straight to increasing SYMPREC (x10, capped at 1e-4)."""
    Incar({"KSPACING": 0.3, "SYMPREC": symprec}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text("rotation matrix was not found (increase SYMPREC)\n")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"SYMPREC": expected}}}]


@pytest.mark.parametrize(
    ("incar", "expected"),
    [
        ({"ALGO": "F"}, "fast"),
        ({"ALGO": "n"}, "normal"),
        ({"ALGO": "V"}, "veryfast"),
        ({"ALGO": "A"}, "all"),
        ({"ALGO": "Conjugate"}, "all"),
        ({"ALGO": "D"}, "damped"),
        ({"ALGO": "Exact"}, "exact"),
        ({"ALGO": "None"}, "none"),
        ({"ALGO": "Nothing"}, "nothing"),
        ({"ALGO": "Eigenval"}, "eigenval"),
        ({"ALGO": "CHI"}, "chi"),
        ({"ALGO": "ACFDT"}, "acfdt"),
        ({}, "normal"),
        ({"IALGO": 48}, "veryfast"),
        ({"IALGO": 68}, "fast"),
        ({"IALGO": 58}, "all"),
        ({"IALGO": 53}, "damped"),
    ],
)
def test_get_algo(incar, expected) -> None:
    assert _get_algo(Incar(incar)) == expected


def _setup_error_run(tmp_path: Path, incar: dict, message: str) -> None:
    for name in ("KPOINTS", "POSCAR"):
        shutil.copy(f"{TEST_FILES}/{name}", tmp_path / name)
    Incar(incar).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(f"{message}\n")


@pytest.mark.parametrize(
    ("algo", "message", "expected"),
    [
        ("F", "WARNING in EDDRMM: call to ZHEGV failed", "Normal"),
        ("V", "WARNING in EDDRMM: call to ZHEGV failed", "Normal"),
        ("F", "ERROR EDDIAG: Call to routine ZHEEV failed!", "Normal"),
    ],
)
def test_vasp_error_handler_abbreviated_algo(tmp_path, algo, message, expected) -> None:
    """Abbreviated ALGO values (only the first letter matters in VASP) trigger the same corrections."""
    _setup_error_run(tmp_path, {"ALGO": algo}, message)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert {"dict": "INCAR", "action": {"_set": {"ALGO": expected}}} in dct["actions"]


@pytest.mark.parametrize(
    ("algo", "message"),
    [("A", "Error EDDDAV: Call to ZHEGV failed"), ("N", "ERROR in subspace rotation PSSYEVX")],
)
def test_vasp_error_handler_abbreviated_algo_unchanged(tmp_path, algo, message) -> None:
    """ALGO = A is already All (edddav) and ALGO = N is already Normal (pssyevx), so ALGO is not re-set."""
    _setup_error_run(tmp_path, {"ALGO": algo}, message)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert all("ALGO" not in a["action"].get("_set", {}) for a in dct["actions"] if "dict" in a)


@pytest.mark.parametrize(("algo", "expected"), [("V", "Fast"), ("F", "Normal")])
def test_nonconverging_abbreviated_algo(tmp_path, algo, expected) -> None:
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": algo, "ISMEAR": 0})
    incar.write_file(tmp_path / "INCAR")
    dct = NonConvergingErrorHandler(nionic_steps=3).correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ALGO": expected}}}]


@pytest.mark.parametrize(("algo", "expected"), [("V", "Fast"), ("F", "Normal")])
def test_unconverged_abbreviated_algo(tmp_path, algo, expected) -> None:
    _write_vasprun("vasprun.xml.electronic_veryfast", tmp_path / "vasprun.xml", algo)
    handler = UnconvergedErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert {"dict": "INCAR", "action": {"_set": {"ALGO": expected}}} in dct["actions"]


def _nbands_correction(tmp_path: Path, monkeypatch, incar: dict, outcar_nbands: int | None = None) -> int:
    """Return the NBANDS set for nbands_not_sufficient with NELECT = 40 and the 8-ion test POSCAR."""
    _setup_error_run(tmp_path, incar, "The number of bands is not sufficient to hold all electrons.")
    if outcar_nbands is not None:
        (tmp_path / "OUTCAR").write_text(f"   number of bands    NBANDS=     {outcar_nbands}\n")
    monkeypatch.setattr("custodian.vasp.handlers.load_outcar", lambda _path: SimpleNamespace(nelect=40.0))
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    assert "nbands_not_sufficient" in handler.errors
    dct = handler.correct(directory=tmp_path)
    return next(a["action"]["_set"]["NBANDS"] for a in dct["actions"] if "NBANDS" in a["action"].get("_set", {}))


@pytest.mark.parametrize("ncl_tag", ["LSORBIT", "LNONCOLLINEAR"])
def test_nbands_not_sufficient_noncollinear(tmp_path, monkeypatch, ncl_tag) -> None:
    """The collinear default is max(NINT(40 + 2) / 2 + max(8 / 2, 3), INT(0.6 * 40)) = 25; doubled if noncollinear."""
    assert _nbands_correction(tmp_path, monkeypatch, {"ISPIN": 1}) == 25
    assert _nbands_correction(tmp_path, monkeypatch, {"ISPIN": 1, ncl_tag: True}) == 50


def test_nbands_not_sufficient_spin_polarized(tmp_path, monkeypatch) -> None:
    """ISPIN = 2 adds floor((sum(MAGMOM) + 1) / 2) bands: 4 for the default 1 muB on each of 8 ions."""
    assert _nbands_correction(tmp_path, monkeypatch, {"ISPIN": 2}) == 29
    assert _nbands_correction(tmp_path, monkeypatch, {"ISPIN": 2, "MAGMOM": [5.0] * 8}) == 45


@pytest.mark.parametrize(("incar_nbands", "outcar_nbands"), [(200, None), (200, 160)])
def test_nbands_not_sufficient_never_lowers(tmp_path, monkeypatch, incar_nbands, outcar_nbands) -> None:
    nbands = _nbands_correction(tmp_path, monkeypatch, {"ISPIN": 1, "NBANDS": incar_nbands}, outcar_nbands)
    assert nbands == incar_nbands


@pytest.mark.parametrize("incar_nbands", [None, 120])
def test_nbands_not_sufficient_no_increase_unrecoverable(tmp_path, monkeypatch, incar_nbands) -> None:
    """If NBANDS cannot be increased beyond what VASP already used (160), there is nothing to try."""
    incar = {"ISPIN": 1} if incar_nbands is None else {"ISPIN": 1, "NBANDS": incar_nbands}
    with pytest.raises(StopIteration):
        _nbands_correction(tmp_path, monkeypatch, incar, outcar_nbands=160)


_CONTCAR_COPY = {"file": "CONTCAR", "action": {"_file_copy": {"dest": "POSCAR"}}}


@pytest.mark.parametrize(
    ("incar", "expected"),
    [
        ({"ALGO": "VeryFast"}, {"ALGO": "Normal"}),
        ({"ALGO": "F"}, {"ALGO": "Normal"}),
        ({"ALGO": "N", "ISMEAR": 0}, {"ALGO": "All", "ISEARCH": 1}),
        ({"ALGO": "Normal", "ISMEAR": 0}, {"ALGO": "All", "ISEARCH": 1}),
        ({}, {"ALGO": "All", "ISEARCH": 1}),  # defaults: ALGO = Normal, ISMEAR = 1
    ],
)
@pytest.mark.parametrize("error", ["zheev", "eddiag"])
def test_zheev_eddiag_algo_escalation(tmp_path, incar, expected, error) -> None:
    """ALGO is escalated VeryFast/Fast -> Normal -> All, never to the expensive ALGO = Exact."""
    shutil.copy(f"{TEST_FILES}/CONTCAR.eddiag", tmp_path / "CONTCAR")
    Incar(incar).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(f"{VaspErrorHandler.error_msgs[error][0]}\n")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [_CONTCAR_COPY, {"dict": "INCAR", "action": {"_set": expected}}]


@pytest.mark.parametrize(
    "incar",
    [
        {"ALGO": "Normal", "ISMEAR": -5},  # ALGO = All with tetrahedron smearing triggers algo_tet
        {"ALGO": "All"},
        {"ALGO": "Conjugate"},
        {"ALGO": "Damped"},
        {"ALGO": "Exact"},
    ],
)
def test_zheev_eddiag_unrecoverable(tmp_path, incar) -> None:
    """With no ALGO change available, no actions (not even the CONTCAR copy) are returned."""
    shutil.copy(f"{TEST_FILES}/CONTCAR.eddiag", tmp_path / "CONTCAR")
    Incar(incar).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(f"{VaspErrorHandler.error_msgs['eddiag'][0]}\n")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == []


def _si_dimer(*extra_species) -> Structure:
    """Two Si atoms 1.0 A apart in a 10 A cubic cell, plus extra species near the first Si."""
    species = ["Si", "Si", *extra_species]
    coords = [[0, 0, 0], [0.1, 0, 0]] + [[0, 0.05, 0]] * len(extra_species)
    return Structure(Lattice.cubic(10), species, coords)


def test_vasp_modder_rejects_unrecognized_action(tmp_path) -> None:
    modder = VaspModder(vi={"INCAR": Incar({"ISMEAR": 0})}, directory=str(tmp_path))
    with pytest.raises(ValueError, match="Unrecognized format"):
        modder.apply_actions([{"action": {"_set": {"ISMEAR": 1}}}])


def test_min_covalent_distance_ratio_skips_dummy_species() -> None:
    """Pairs involving a DummySpecies (no covalent radius) are ignored in either position."""
    ratio = _min_covalent_distance_ratio(_si_dimer(DummySpecies("X")))
    assert ratio == pytest.approx(1.0 / (2 * CovalentRadius.radius["Si"]))


def test_min_covalent_distance_ratio_all_dummy() -> None:
    structure = Structure(Lattice.cubic(10), [DummySpecies("X"), DummySpecies("X")], [[0, 0, 0], [0.1, 0, 0]])
    assert _min_covalent_distance_ratio(structure) is None


def test_min_covalent_distance_ratio_atomic_radius_fallback(monkeypatch) -> None:
    """Without a tabulated covalent radius, the atomic radius is used instead."""
    monkeypatch.delitem(CovalentRadius.radius, "Si")
    ratio = _min_covalent_distance_ratio(_si_dimer())
    assert ratio == pytest.approx(1.0 / (2 * float(Element("Si").atomic_radius)))


@pytest.mark.parametrize(
    ("incar", "expected"),
    [({"ALGO": "  "}, "normal"), ({"ALGO": "Old Fast"}, "fast"), ({"ALGO": "OV"}, "veryfast")],
)
def test_get_algo_blank_and_old(incar, expected) -> None:
    """A blank ALGO is the VASP default; vasp.6 'Old' variants map to the vasp.5 algorithms."""
    assert _get_algo(incar) == expected


def _correct_error(tmp_path: Path, incar: dict, message: str, kpoints: Kpoints | None = None) -> dict:
    """Run VaspErrorHandler.check/correct once for one error message and return the correction."""
    _setup_error_run(tmp_path, incar, message)
    if kpoints is not None:
        kpoints.write_file(tmp_path / "KPOINTS")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    return handler.correct(directory=tmp_path)


_GAMMA_444 = Kpoints.gamma_automatic((4, 4, 4))
_MP_444 = Kpoints.monkhorst_automatic((4, 4, 4))


@pytest.mark.parametrize(
    ("incar", "message", "kpoints", "expected"),
    [
        pytest.param(
            {"KSPACING": 0.5, "KGAMMA": False, "ISMEAR": -5},
            "DENTET",
            None,
            [{"dict": "INCAR", "action": {"_set": {"KGAMMA": True}}}],
            id="dentet-kspacing-recentre-at-gamma",
        ),
        pytest.param(
            {"ISMEAR": 0},
            "Could not get correct shifts",
            _MP_444,
            [{"dict": "KPOINTS", "action": {"_set": {"generation_style": "Gamma"}}}],
            id="incorrect_shift-mp-to-gamma",
        ),
        pytest.param(
            {"ISMEAR": 0},
            "Found some non-integer element in rotation matrix",
            _GAMMA_444,
            [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}],
            id="rot_matrix-gamma-isym0",
        ),
        pytest.param(
            {"ISMEAR": 0, "ISYM": 0},
            "Found some non-integer element in rotation matrix",
            _GAMMA_444,
            [],
            id="rot_matrix-symmetry-off-unrecoverable",
        ),
        pytest.param(
            {"ISMEAR": 0},
            "internal error in subroutine PRICEL",
            None,
            [{"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-8, "ISYM": 0}}}],
            id="pricel",
        ),
        pytest.param(
            {"ISMEAR": 0, "SYMPREC": 1e-8},
            "internal error in subroutine PRICEL",
            None,
            [],
            id="pricel-symprec-already-tight",
        ),
        pytest.param(
            {"KPAR": 4, "LELF": True},
            "ELF: KPAR>1 not implemented",
            None,
            [{"dict": "INCAR", "action": {"_set": {"KPAR": 1}}}],
            id="elf_kpar",
        ),
        pytest.param(
            {"SYMPREC": 1e-6},
            "determination of the symmetry of your systems shows a strong",
            None,
            [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}],
            id="symprec_noise-symprec-already-tight",
        ),
        pytest.param(
            {"NCORE": 4, "LCALCEPS": True},
            "PEAD routines do not work for NCORE",
            None,
            [{"dict": "INCAR", "action": {"_unset": {"NCORE": 0}}}],
            id="dfpt_ncore",
        ),
    ],
)
def test_vasp_error_handler_single_corrections(tmp_path, incar, message, kpoints, expected) -> None:
    """Each error maps to the expected correction, which is written to INCAR/KPOINTS."""
    dct = _correct_error(tmp_path, incar, message, kpoints)
    assert dct["actions"] == expected
    written = Incar.from_file(tmp_path / "INCAR")
    for action in expected:
        if action["dict"] == "KPOINTS":
            assert Kpoints.from_file(tmp_path / "KPOINTS").style == Kpoints.supported_modes.Gamma
            continue
        for key, val in action["action"].get("_set", {}).items():
            assert written[key] == val
        for key in action["action"].get("_unset", {}):
            assert key not in written


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("not all point group operations", []),
        ("internal error in subroutine PRICEL", [{"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-8}}}]),
        ("RHOSYG internal error", []),
    ],
    ids=["ibzkpt", "pricel", "rhosyg"],
)
def test_isym_minus_one_is_kept(tmp_path, message, expected) -> None:
    """ISYM = -1 switches all symmetry off, so no fix may raise it to 0."""
    _setup_error_run(tmp_path, {"ISYM": -1, "SYMPREC": 1e-4 if "RHOSYG" in message else 1e-5}, message)
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    assert (handler.correct(directory=tmp_path)["actions"] or []) == expected
    assert Incar.from_file(tmp_path / "INCAR")["ISYM"] == -1


def test_ibzkpt_ladder(tmp_path) -> None:
    """ibzkpt: ISYM = 0, then SYMPREC = 1e-6, then nothing left to try."""
    _setup_error_run(tmp_path, {"ISMEAR": 0}, "not all point group operations")
    handler = VaspErrorHandler()
    expected = [
        [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}],
        [{"dict": "INCAR", "action": {"_set": {"SYMPREC": 1e-6}}}],
        [],
    ]
    for step, actions in enumerate(expected, start=1):
        assert handler.check(directory=tmp_path)
        assert handler.correct(directory=tmp_path)["actions"] == actions
        assert handler.error_count["ibzkpt"] == step
    incar = Incar.from_file(tmp_path / "INCAR")
    assert incar["ISYM"] == 0
    assert incar["SYMPREC"] == pytest.approx(1e-6)


def test_fexcf_ladder(tmp_path) -> None:
    """fexcf: restart from CONTCAR, then IBRION 1 -> 2, then nothing left to try."""
    _setup_error_run(tmp_path, {"IBRION": 1, "NSW": 50}, "supplied exchange-correlation table")
    contcar = Structure.from_file(tmp_path / "POSCAR")
    contcar.perturb(0.05)
    contcar.to(filename=str(tmp_path / "CONTCAR"), fmt="poscar")
    handler = VaspErrorHandler()

    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == [_CONTCAR_COPY]
    assert (tmp_path / "POSCAR").read_text() == (tmp_path / "CONTCAR").read_text()

    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == [{"dict": "INCAR", "action": {"_set": {"IBRION": 2}}}]
    assert Incar.from_file(tmp_path / "INCAR")["IBRION"] == 2

    assert handler.check(directory=tmp_path)
    assert handler.correct(directory=tmp_path)["actions"] == []
    assert handler.error_count["fexcf"] == 3


def test_fexcf_without_contcar(tmp_path) -> None:
    """Without a valid CONTCAR the first fexcf correction has nothing to do."""
    assert _correct_error(tmp_path, {"IBRION": 2}, "supplied exchange-correlation table")["actions"] == []


def test_brmix_valid_outcar_reruns_with_istart(tmp_path, monkeypatch) -> None:
    """With a valid, unstopped OUTCAR the first BRMIX correction just restarts from the WAVECAR."""
    monkeypatch.setattr("custodian.vasp.handlers.load_outcar", lambda _path: SimpleNamespace(is_stopped=False))
    _setup_error_run(tmp_path, {"ISMEAR": 0}, "BRMIX: very serious problems")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISTART": 1}}}]
    assert handler.error_count["brmix"] == 1
    assert Incar.from_file(tmp_path / "INCAR")["ISTART"] == 1


def test_brmix_ignored_for_charged_cell(tmp_path) -> None:
    """BRMIX is expected when NELECT is set (charged cells), so it is not flagged."""
    _setup_error_run(tmp_path, {"NELECT": 41}, "BRMIX: very serious problems")
    assert not VaspErrorHandler().check(directory=tmp_path)


def test_zpotrf_first_step_without_oszicar(tmp_path) -> None:
    """Without a readable OSZICAR the run is treated as on its first ionic step, so POTIM is kept.

    With no close contacts in the structure, only symmetry is switched off.
    """
    dct = _correct_error(tmp_path, {"NSW": 10, "ISIF": 3, "POTIM": 0.5}, "LAPACK: Routine ZPOTRF failed")
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISYM": 0}}}]
    assert Incar.from_file(tmp_path / "INCAR")["POTIM"] == 0.5


@pytest.mark.parametrize("dipole_tags", [{}, {"IDIPOL": 3, "DIPOL": [0.5, 0.5, 0.25], "EFIELD": 0.1}])
def test_triple_product_inverts_lattice_vectors(tmp_path, dipole_tags) -> None:
    """A left-handed basis is made right-handed without moving any lattice vector to another position."""
    _setup_error_run(tmp_path, {"ISMEAR": 0} | dipole_tags, "ERROR: the triple product of the basis vectors")
    # Written by hand: pymatgen's POSCAR writer would invert a left-handed lattice.
    (tmp_path / "POSCAR").write_text(
        "Si2\n1.0\n4 0 0\n0 0 5\n0 6 0\nSi\n2\nSelective dynamics\ndirect\n0 0 0 T T F Si\n0.25 0.5 0.75 F T T Si\n"
    )
    left_handed = Structure.from_file(tmp_path / "POSCAR")
    assert np.linalg.det(left_handed.lattice.matrix) < 0
    kpoints = (tmp_path / "KPOINTS").read_text()
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    actions = handler.correct(directory=tmp_path)["actions"]
    assert actions[0]["dict"] == "POSCAR"
    assert actions[0]["transformation"]["@class"] == "SupercellTransformation"

    new = Structure.from_file(tmp_path / "POSCAR")
    assert new.lattice.matrix == pytest.approx(-left_handed.lattice.matrix)
    assert np.linalg.det(new.lattice.matrix) > 0
    # Same crystal: the atoms only differ from their old positions by whole lattice vectors.
    shift = (new.cart_coords - left_handed.cart_coords) @ np.linalg.inv(left_handed.lattice.matrix)
    assert shift == pytest.approx(np.round(shift))
    assert [list(flags) for flags in new.site_properties["selective_dynamics"]] == [
        [True, True, False],
        [False, True, True],
    ]
    assert (tmp_path / "KPOINTS").read_text() == kpoints

    incar = Incar.from_file(tmp_path / "INCAR")
    if dipole_tags:
        assert incar["IDIPOL"] == 3
        assert incar["DIPOL"] == pytest.approx([0.5, 0.5, 0.75])
        assert incar["EFIELD"] == pytest.approx(-0.1)
    else:
        assert len(actions) == 1


@pytest.mark.parametrize(
    ("kpoints", "changed"),
    [
        ("Explicit\n2\nReciprocal\n0 0 0 1\n0.1 0.2 0.3 3\n", True),
        ("Line\n10\nLine_mode\nReciprocal\n0 0 0 ! G\n0.5 0 0.25 ! X\n", True),
        ("Generating vectors\n0\nReciprocal\n0.25 0 0\n0 0.25 0\n0 0 0.25\n0.1 0 0\n", True),
        ("Shifted\n0\nGamma\n4 2 3\n0.25 0 0\n", True),
        ("Half shift\n0\nMonkhorst\n4 2 3\n0.5 0.5 0\n", False),
        ("Explicit\n1\nCartesian\n0.1 0.2 0.3 1\n", False),
        ("Line\n10\nLine_mode\nCartesian\n0 0 0 ! G\n0.5 0 0.25 ! X\n", False),
    ],
)
def test_triple_product_keeps_kpoints(tmp_path, kpoints, changed) -> None:
    """Coordinates relative to the reciprocal lattice vectors are inverted along with them."""
    _setup_error_run(tmp_path, {"ISMEAR": 0}, "ERROR: the triple product of the basis vectors")
    (tmp_path / "POSCAR").write_text("Si\n1.0\n4 0 0\n0 0 5\n0 6 0\nSi\n1\ndirect\n0 0 0 Si\n")
    (tmp_path / "KPOINTS").write_text(kpoints)
    old = Kpoints.from_file(tmp_path / "KPOINTS")
    handler = VaspErrorHandler()
    assert handler.check(directory=tmp_path)
    actions = handler.correct(directory=tmp_path)["actions"]
    assert any(action["dict"] == "KPOINTS" for action in actions) == changed

    new = Kpoints.from_file(tmp_path / "KPOINTS")
    assert new.style == old.style
    if not changed:
        assert (tmp_path / "KPOINTS").read_text() == kpoints
    elif old.style in {Kpoints.supported_modes.Gamma, Kpoints.supported_modes.Monkhorst}:
        assert new.kpts == old.kpts
        assert new.kpts_shift == pytest.approx([-x for x in old.kpts_shift])
    else:
        # Same points in the basis of the new reciprocal vectors, which are the negated old ones
        assert np.array(new.kpts) == pytest.approx(-np.array(old.kpts))
        assert new.kpts_shift == pytest.approx(old.kpts_shift)
        assert new.kpts_weights == old.kpts_weights


def test_algo_tet_second_error_warns_for_dos_run(tmp_path) -> None:
    """A repeated algo_tet on a DOS run (NEDOS set) falls back to Gaussian smearing and warns."""
    _setup_error_run(tmp_path, {"ALGO": "Fast", "ISMEAR": -5, "NEDOS": 2001}, "ALGO=A and IALGO=5X tend to fail")
    handler = VaspErrorHandler()
    handler.error_count["algo_tet"] = 1
    assert handler.check(directory=tmp_path)
    with pytest.warns(UserWarning, match="DOS run"):
        dct = handler.correct(directory=tmp_path)
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}}]
    assert handler.error_count["algo_tet"] == 2


def test_default_nbands_non_numeric_magmom() -> None:
    """An unparseable MAGMOM adds no extra bands for ISPIN = 2."""
    assert VaspErrorHandler._default_nbands({"ISPIN": 2, "MAGMOM": ["8*1.0"]}, 40, 8) == 25


def test_get_nbands_from_outcar_skips_malformed_line(tmp_path) -> None:
    (tmp_path / "OUTCAR").write_text("   NBANDS=  ***\n   number of bands    NBANDS=     24\n")
    assert VaspErrorHandler._get_nbands_from_outcar(str(tmp_path)) == 24


def test_drift_check_needs_outcar_and_enough_steps(tmp_path) -> None:
    Incar({"EDIFFG": -0.01, "NSW": 99}).write_file(tmp_path / "INCAR")
    # No OUTCAR: the check cannot be performed.
    assert not DriftErrorHandler(max_drift=0.0001).check(directory=str(tmp_path))
    shutil.copy(f"{TEST_FILES}/drift/OUTCAR", tmp_path / "OUTCAR")
    assert DriftErrorHandler(max_drift=0.0001).check(directory=str(tmp_path))
    # Fewer ionic steps than to_average: not enough data to average.
    assert not DriftErrorHandler(max_drift=0.0001, to_average=1000).check(directory=str(tmp_path))


def test_mesh_symmetry_check_skips(tmp_path, monkeypatch) -> None:
    """MeshSymmetry is ignored with KSPACING, for converged runs and when the message is absent."""
    Incar({"KSPACING": 0.3}).write_file(tmp_path / "INCAR")
    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    handler = MeshSymmetryErrorHandler()
    assert not handler.check(directory=tmp_path)

    Incar({"ISYM": 2}).write_file(tmp_path / "INCAR")
    _MP_444.write_file(tmp_path / "KPOINTS")
    assert handler.check(directory=tmp_path)  # no vasprun.xml

    (tmp_path / "vasp.out").write_text("nothing to see here\n")
    assert not handler.check(directory=tmp_path)

    (tmp_path / "vasp.out").write_text(MESH_SYMMETRY_MSG)
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: SimpleNamespace(converged=True))
    assert not handler.check(directory=tmp_path)


@pytest.mark.parametrize(
    "handler_cls",
    [UnconvergedErrorHandler, IncorrectSmearingHandler, KspacingMetalHandler, PositiveEnergyErrorHandler],
)
def test_output_based_checks_without_output(tmp_path, handler_cls) -> None:
    """Handlers that parse vasprun.xml/OSZICAR do not flag missing output as an error."""
    assert not handler_cls().check(directory=str(tmp_path))


def test_potim_check_without_oszicar(tmp_path) -> None:
    assert not PotimErrorHandler().check(directory=str(tmp_path))


def test_potim_check_below_threshold() -> None:
    assert not PotimErrorHandler(dE_threshold=1e6).check(directory=f"{TEST_FILES}/potim")


def test_nonconverging_check_without_oszicar(tmp_path) -> None:
    Incar({"NELM": 60}).write_file(tmp_path / "INCAR")
    assert not NonConvergingErrorHandler().check(directory=str(tmp_path))


def test_unconverged_hybrid_tetrahedron_falls_back_to_normal(tmp_path, monkeypatch) -> None:
    """A hybrid with IALGO = 5X and ISMEAR < 0 (prone to algo_tet) is moved to ALGO = Normal."""
    incar = Incar({"LHFCALC": True, "IALGO": 58, "ISMEAR": -5})
    incar.write_file(tmp_path / "INCAR")
    vasprun = SimpleNamespace(
        incar=incar,
        converged=False,
        converged_electronic=False,
        final_structure=Structure.from_file(f"{TEST_FILES}/POSCAR"),
    )
    monkeypatch.setattr("custodian.vasp.handlers.load_vasprun", lambda _path: vasprun)
    dct = UnconvergedErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["Unconverged"], "actions": [{"dict": "INCAR", "action": {"_set": {"ALGO": "Normal"}}}]}
    assert Incar.from_file(tmp_path / "INCAR")["ALGO"] == "Normal"


def test_large_sigma_check_skips_tetrahedron(tmp_path) -> None:
    Incar({"ISMEAR": -5}).write_file(tmp_path / "INCAR")
    assert not LargeSigmaHandler().check(directory=str(tmp_path))


@pytest.mark.parametrize(
    ("ismear", "expected"),
    [(1, [{"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}}]), (0, [])],
)
def test_large_sigma_at_min_sigma(tmp_path, ismear, expected) -> None:
    """Once SIGMA cannot be reduced further, Methfessel-Paxton falls back to Gaussian smearing."""
    Incar({"ISMEAR": ismear, "SIGMA": 0.001}).write_file(tmp_path / "INCAR")
    handler = LargeSigmaHandler(min_sigma=0.001)
    handler.entropy_per_atom = 0.01
    dct = handler.correct(directory=str(tmp_path))
    assert dct == {"errors": ["LargeSigma"], "actions": expected}


def test_potim_halved(tmp_path) -> None:
    """A POTIM that is not yet small is halved before switching to damped MD."""
    Incar({"IBRION": 2, "POTIM": 0.5}).write_file(tmp_path / "INCAR")
    dct = PotimErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["POTIM"], "actions": [{"dict": "INCAR", "action": {"_set": {"POTIM": 0.25}}}]}
    assert Incar.from_file(tmp_path / "INCAR")["POTIM"] == 0.25


def _setup_lost_magmom_run(tmp_path: Path, first_magmom: float = 0.41, last_magmom: float = 0.0, **incar) -> None:
    """Write the INCAR and a real OUTCAR of a relaxation with 3 ionic steps and 2 atoms.

    All moments in this OUTCAR are 0. Those of the first and the last table are replaced by
    antiparallel moments of the given size, so the total moment is always 0.
    """
    Incar({"IBRION": 2, "ISPIN": 2, "MAGMOM": [1, -1], "POTIM": 0.5, **incar}).write_file(tmp_path / "INCAR")
    with zopen(f"{TEST_FILES}/io/OUTCAR.gz", mode="rt", encoding="utf-8") as file:
        before, *tables = file.read().split("magnetization (x)")
    for idx, magmom in ((0, first_magmom), (-1, last_magmom)):
        for site, value in ((1, magmom), (2, -magmom)):
            tables[idx] = re.sub(rf"(\n +{site} .+ )-?0\.000(?=\n)", rf"\g<1>{value:.3f}", tables[idx], count=1)
    (tmp_path / "OUTCAR").write_text("magnetization (x)".join([before, *tables]))


def test_lost_magmom(tmp_path) -> None:
    _setup_lost_magmom_run(tmp_path)
    shutil.copy(f"{TEST_FILES}/POSCAR", tmp_path / "POSCAR")
    deleted = ("CHGCAR", "TAUCAR", "WAVECAR", "OSZICAR", "vasprun.xml")
    for file in (*deleted, "CONTCAR", "vasp.out"):
        (tmp_path / file).write_text("from the run without moments")
    handler = LostMagmomErrorHandler()
    assert handler.check(directory=str(tmp_path))
    dct = handler.correct(directory=str(tmp_path))
    assert dct["errors"] == ["Lost magmom"]
    assert dct["actions"][0] == {"dict": "INCAR", "action": {"_set": {"POTIM": 0.25}}}
    incar = Incar.from_file(tmp_path / "INCAR")
    assert incar["POTIM"] == 0.25
    assert incar["MAGMOM"] == [1, -1]
    assert not any((tmp_path / file).exists() for file in (*deleted, "OUTCAR"))
    assert (tmp_path / "vasp.out").read_text() == ""
    poscar = Path(f"{TEST_FILES}/POSCAR").read_text()
    assert (tmp_path / "POSCAR").read_text() == (tmp_path / "CONTCAR").read_text() == poscar
    assert (tmp_path / "error.1.tar.gz").is_file()


def test_lost_magmom_in_custodian(tmp_path) -> None:
    """A running job without moments is stopped, and the third job without moments is accepted.

    The second job ends by itself. The other handlers must not correct it as well.
    """
    _setup_lost_magmom_run(tmp_path)
    outcar = (tmp_path / "OUTCAR").read_text()
    for file in ("KPOINTS", "POSCAR", "POTCAR.gz"):
        shutil.copy(f"{TEST_FILES}/unconverged/{file}", tmp_path)
    runs = []

    class RelaxJob(Job):
        name = "relax"

        def setup(self, directory="./") -> None:
            pass

        def run(self, directory="./"):
            Path(f"{directory}/OUTCAR").write_text(outcar)
            if len(runs) < 2:
                shutil.copy(f"{TEST_FILES}/potim/OSZICAR", directory)
                shutil.copy(f"{TEST_FILES}/unconverged/vasprun.xml.ionic", f"{directory}/vasprun.xml")
            incar = Incar.from_file(f"{directory}/INCAR")
            process = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({0 if runs else 30})"])
            if runs:
                process.wait()
            runs.append((incar["IBRION"], incar["POTIM"], process))
            return process

        def postprocess(self, directory="./") -> None:
            pass

    handlers = [LostMagmomErrorHandler(), PotimErrorHandler(), UnconvergedErrorHandler()]
    Custodian(
        handlers, [RelaxJob()], max_errors=3, polling_time_step=0.1, monitor_freq=1, directory=str(tmp_path)
    ).run()
    assert [(ibrion, potim, process.returncode != 0) for ibrion, potim, process in runs] == [
        (2, 0.5, True),
        (2, 0.25, False),
        (2, 0.125, False),
    ]


@pytest.mark.parametrize(("last_magmom", "lost"), [("0.000", True), ("-2.000", False)])
def test_lost_magmom_single_atom(tmp_path, last_magmom, lost) -> None:
    """VASP prints no total for a single atom."""
    _setup_lost_magmom_run(tmp_path, MAGMOM=[-2.2])
    before = (tmp_path / "OUTCAR").read_text().split("magnetization (x)")[0]
    table = "magnetization (x)\n\n# of ion       s       p       d       tot\n" + "-" * 42
    table += "\n    1       -0.007  -0.038   0.000   {}\n \n"
    (tmp_path / "OUTCAR").write_text(before + table.format("-2.215") + table.format(last_magmom))
    assert LostMagmomErrorHandler().check(directory=str(tmp_path)) is lost


def test_lost_magmom_no_magmom_in_incar(tmp_path) -> None:
    """Without MAGMOM, the moments may come from a WAVECAR or CHGCAR, which the correction deletes."""
    _setup_lost_magmom_run(tmp_path)
    incar = Incar.from_file(tmp_path / "INCAR")
    del incar["MAGMOM"]
    incar.write_file(tmp_path / "INCAR")
    assert not LostMagmomErrorHandler().check(directory=str(tmp_path))


def test_lost_magmom_limit(tmp_path) -> None:
    """Moments of at most 0.1 muB count as lost."""
    _setup_lost_magmom_run(tmp_path, last_magmom=0.1)
    assert LostMagmomErrorHandler().check(directory=str(tmp_path))


@pytest.mark.parametrize(
    "run",
    [
        {"last_magmom": 0.38},
        {"last_magmom": 0.101},  # just above the limit of 0.1
        {"first_magmom": 0.1},
        {"ISPIN": 1},
        {"IBRION": 1},
        {"LSORBIT": True, "MAGMOM": [0, 0, 1, 0, 0, -1]},
        {"LNONCOLLINEAR": True, "MAGMOM": [0, 0, 1, 0, 0, -1]},
    ],
    ids=str,
)
def test_lost_magmom_not_flagged(tmp_path, run) -> None:
    _setup_lost_magmom_run(tmp_path, **run)
    assert not LostMagmomErrorHandler().check(directory=str(tmp_path))


def test_lost_magmom_incomplete_outcar(tmp_path) -> None:
    """Only complete tables count, so a missing, empty, or partly written OUTCAR is not an error."""
    _setup_lost_magmom_run(tmp_path)
    outcar = tmp_path / "OUTCAR"
    first, second, _ = outcar.read_text().split("magnetization (x)", maxsplit=2)
    handler = LostMagmomErrorHandler()
    # the second table ends after its first row
    for text in (f"{first}magnetization (x){second}magnetization (x)\n \n# of ion  tot\n-----\n    1    0.000\n", ""):
        outcar.write_text(text)
        tracked_lru_cache.tracked_cache_clear()
        assert not handler.check(directory=str(tmp_path))
    outcar.unlink()
    tracked_lru_cache.tracked_cache_clear()
    assert not handler.check(directory=str(tmp_path))


def test_frozen_job_check(tmp_path) -> None:
    (tmp_path / "vasp.out").write_text("")
    handler = FrozenJobErrorHandler(timeout=3600)
    assert not handler.check(directory=str(tmp_path))
    old = dt.datetime.now().timestamp() - 7200
    os.utime(tmp_path / "vasp.out", (old, old))
    assert handler.check(directory=str(tmp_path))


def test_nonconverging_tetrahedron_dos_run(tmp_path) -> None:
    """ALGO = All with ISMEAR < 0 switches to Gaussian smearing, warning if it looks like a DOS run."""
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": "All", "ISMEAR": -5, "NEDOS": 2001})
    incar.write_file(tmp_path / "INCAR")
    with pytest.warns(UserWarning, match="DOS run"):
        dct = NonConvergingErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"ISMEAR": 0, "SIGMA": 0.05}}}]


def test_nonconverging_large_cell_sets_amin(tmp_path) -> None:
    """A lattice vector > 50 A gets AMIN = 0.01, which takes the place of the ALGO ladder step."""
    shutil.copytree(f"{TEST_FILES}/nonconv", tmp_path, dirs_exist_ok=True)
    Structure(Lattice.tetragonal(5, 60), ["Si"], [[0, 0, 0]]).to(filename=str(tmp_path / "CONTCAR"), fmt="poscar")
    incar = Incar.from_file(tmp_path / "INCAR")
    incar.update({"ALGO": "Fast", "ISMEAR": 0})
    incar.write_file(tmp_path / "INCAR")
    dct = NonConvergingErrorHandler().correct(directory=str(tmp_path))
    assert dct["actions"] == [{"dict": "INCAR", "action": {"_set": {"AMIN": 0.01}}}]


@pytest.mark.parametrize(
    ("env", "expected"),
    [({"PBS_WALLTIME": "7200"}, 7200), ({"SBATCH_TIMELIMIT": "60"}, 3600), ({}, None)],
)
def test_walltime_from_environment(monkeypatch, env, expected) -> None:
    for var in ("PBS_WALLTIME", "SBATCH_TIMELIMIT", "CUSTODIAN_WALLTIME_START"):
        monkeypatch.delenv(var, raising=False)
    for var, val in env.items():
        monkeypatch.setenv(var, val)
    handler = WalltimeHandler()
    assert handler.wall_time == expected
    if expected is None:
        assert not handler.check()


@pytest.mark.parametrize(
    ("time_limit", "expected"),
    [
        ("90", 5400),
        ("30:15", 1815),
        ("01:00:00", 3600),
        ("2-00", 172800),
        ("1-02:30", 95400),
        ("1-02:03:04", 93784),
        ("UNLIMITED", None),
    ],
)
def test_walltime_sbatch_timelimit_formats(monkeypatch, time_limit, expected) -> None:
    monkeypatch.delenv("PBS_WALLTIME", raising=False)
    monkeypatch.delenv("CUSTODIAN_WALLTIME_START", raising=False)
    monkeypatch.setenv("SBATCH_TIMELIMIT", time_limit)
    assert WalltimeHandler().wall_time == expected


def test_checkpoint_handler(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    handler = CheckpointHandler(interval=3600)
    assert str(handler) == "CheckpointHandler with interval 3600"
    assert not handler.check(directory=str(tmp_path))

    handler.start_time -= dt.timedelta(hours=2)
    assert handler.check(directory=str(tmp_path))
    dct = handler.correct(directory=str(tmp_path))
    assert dct["errors"] == ["Checkpoint reached"]
    assert [a["file"] for a in dct["actions"]] == ["STOPCAR", "chkpt.yaml"]
    assert (tmp_path / "STOPCAR").read_text() == "LSTOP = .TRUE."
    assert (tmp_path / "chkpt.yaml").read_text().startswith("Index: 0")
    assert handler.chk_counter == 1
    # The clock is reset after checkpointing.
    assert not handler.check(directory=str(tmp_path))


@pytest.mark.parametrize("handler_cls", [CheckpointHandler, WalltimeHandler])
def test_stopcar_written_to_run_directory(tmp_path, monkeypatch, handler_cls) -> None:
    monkeypatch.delenv("CUSTODIAN_WALLTIME_START", raising=False)
    (run_dir := tmp_path / "run").mkdir()
    (elsewhere := tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(elsewhere)
    handler_cls().correct(directory=str(run_dir))
    assert not (elsewhere / "STOPCAR").exists()
    assert (run_dir / "STOPCAR").read_text() == "LSTOP = .TRUE."


def _setup_stopped_run(run_dir: Path) -> None:
    run_dir.mkdir()
    shutil.copy(f"{TEST_FILES}/POSCAR", run_dir / "POSCAR")
    contcar = Structure.from_file(run_dir / "POSCAR")
    contcar.perturb(0.05)
    contcar.to(filename=str(run_dir / "CONTCAR"), fmt="poscar")
    (run_dir / "chkpt.yaml").write_text('Index: 3\nTime: "2026-01-01 00:00:00"')


def test_stopped_run_handler(tmp_path, monkeypatch) -> None:
    """A checkpointed run is archived and restarted from CONTCAR."""
    _setup_stopped_run(run_dir := tmp_path / "run")
    monkeypatch.chdir(run_dir)
    handler = StoppedRunHandler()
    assert handler.check()
    dct = handler.correct()
    assert dct["errors"] == ["Stopped run."]
    assert dct["actions"][0] == _CONTCAR_COPY
    assert dct["actions"][1]["Checkpoint"].endswith("vasp.chk.3.tar.gz")
    assert (run_dir / "POSCAR").read_text() == (run_dir / "CONTCAR").read_text()
    with tarfile.open(run_dir / "vasp.chk.3.tar.gz") as tar:
        assert "./CONTCAR" in tar.getnames()


def test_stopped_run_handler_archives_directory(tmp_path, monkeypatch) -> None:
    _setup_stopped_run(run_dir := tmp_path / "run")
    (elsewhere := tmp_path / "elsewhere").mkdir()
    (elsewhere / "unrelated.txt").write_text("not part of the run")
    monkeypatch.chdir(elsewhere)
    StoppedRunHandler().correct(directory=str(run_dir))
    with tarfile.open(run_dir / "vasp.chk.3.tar.gz") as tar:
        names = tar.getnames()
    assert "./CONTCAR" in names
    assert "./unrelated.txt" not in names


@pytest.mark.parametrize(
    ("incar", "expected"),
    [
        ({"ALGO": "Normal", "IBRION": 2, "POTIM": 0.5}, [{"dict": "INCAR", "action": {"_set": {"POTIM": 0.25}}}]),
        ({"ALGO": "Normal", "IBRION": -1}, None),
        ({"ALGO": "Normal"}, None),  # static run: IBRION defaults to -1
        ({"ALGO": "Normal", "NSW": 50}, [{"dict": "INCAR", "action": {"_set": {"POTIM": 0.25}}}]),
    ],
)
def test_positive_energy_on_normal(tmp_path, incar, expected) -> None:
    """With ALGO = Normal, relaxations halve POTIM; static runs are unrecoverable."""
    Incar(incar).write_file(tmp_path / "INCAR")
    dct = PositiveEnergyErrorHandler().correct(directory=str(tmp_path))
    assert dct == {"errors": ["Positive energy"], "actions": expected}
    assert Incar.from_file(tmp_path / "INCAR") == {**incar, **(expected[0]["action"]["_set"] if expected else {})}
