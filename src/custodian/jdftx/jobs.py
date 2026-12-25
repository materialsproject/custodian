"""This module implements basic kinds of jobs for JDFTx runs."""

import logging
import os
import signal
import shlex
import subprocess

import psutil

from custodian.custodian import Job

logger = logging.getLogger(__name__)


class JDFTxJob(Job):
    """A basic JDFTx job. Runs whatever is in the working directory."""

    def __init__(
        self,
        jdftx_cmd,
        input_file="init.in",
        output_file="jdftx.out",
        stderr_file="std_err.txt",
    ) -> None:
        """
        Args:
            jdftx_cmd (str): Command to run JDFTx as a string.
            input_file (str): Name of the file to use as input to JDFTx
                executable. Defaults to "init.in"
            output_file (str): Name of file to direct standard out to.
                Defaults to "jdftx.out".
            stderr_file (str): Name of file to direct standard error to.
                Defaults to "std_err.txt".
        """
        self.jdftx_cmd = jdftx_cmd
        self.input_file = input_file
        self.output_file = output_file
        self.stderr_file = stderr_file

    def setup(self, directory="./") -> None:
        """No setup required."""

    def run(self, directory="./"):
        """
        Perform the actual JDFTx run.

        Returns:
            (subprocess.Popen) Used for monitoring.
        """
        cmd = self.jdftx_cmd + " -i " + self.input_file + " -o " + self.output_file
        logger.info(f"Running {cmd}")
        with (
            open(os.path.join(directory, self.output_file), "w") as f_std,
            open(os.path.join(directory, self.stderr_file), "w", buffering=1) as f_err,
        ):
            # use line buffering for stderr
            self._process = subprocess.Popen(
                shlex.split(cmd), cwd=directory, stdout=f_std, stderr=f_err, shell=False
            )
            return self._process

    def postprocess(self, directory="./") -> None:
        """No post-processing required."""

    def terminate(self, directory="./") -> None:
        """Terminate JDFTx.

        Sends SIGTERM/SIGKILL to the process group associated with the JDFTx job,
        rather than using killall which indiscriminately kills all processes with
        the given name. This is important when Custodian runs on a different node
        than the JDFTx processes.

        Args:
            directory: Directory of the JDFTx run (not used directly but kept for
                interface consistency).
        """
        if not hasattr(self, "_process") or self._process is None or self._process.poll() is not None:
            logger.warning("No running JDFTx process found to terminate")
            return

        pid = self._process.pid

        if os.name != "nt":
            # Look up process group ID
            try:
                pgid = os.getpgid(pid)
            except ProcessLookupError:
                logger.warning(f"Process group for {pid} not found")
                # Fall back to terminating the process directly
                try:
                    self._process.terminate()
                    self._process.wait(timeout=10)
                    logger.info(f"Process {pid} terminated")
                    return
                except (subprocess.TimeoutExpired, Exception) as exc:
                    logger.warning(f"Failed to terminate process {pid}: {exc}")
                    return

            # Send SIGTERM to the entire process group
            logger.info(f"Sending SIGTERM to process group {pgid}")
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                logger.warning(f"Process group {pgid} not found")
                return
            except OSError as exc:
                logger.warning(f"SIGTERM to process group {pgid} failed: {exc}")
                return
            else:
                # Wait for graceful termination
                try:
                    self._process.wait(timeout=10)
                    logger.info(f"Process {pid} terminated gracefully")
                    return
                except subprocess.TimeoutExpired:
                    logger.warning(f"SIGTERM timeout (10s), sending SIGKILL")

            # Escalate to SIGKILL
            logger.info(f"Sending SIGKILL to process group {pgid}")
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                logger.warning(f"Process group {pgid} not found")
                return
            except OSError as exc:
                logger.warning(f"SIGKILL to process group {pgid} failed: {exc}")
                return
            else:
                # Wait for process to die
                try:
                    self._process.wait(timeout=10)
                    logger.info(f"Process {pid} killed with SIGKILL")
                    return
                except subprocess.TimeoutExpired:
                    pass  # Fall through to parent process fallback

        # Fall back to killing the parent process
        logger.warning(f"Falling back to killing parent process {pid}")
        try:
            self._process.terminate()
            self._process.wait(timeout=10)
            logger.info(f"Process {pid} terminated")
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
            logger.info(f"Process {pid} killed")

    @staticmethod
    def terminate_process(proc, timeout=5):
        """Terminate a process gracefully, then forcefully if necessary."""
        try:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except psutil.TimeoutExpired:
                # If process is still running after the timeout, kill it
                logger.warning(f"Process {proc.pid} did not terminate gracefully, killing it.")
                proc.kill()
            else:
                logger.info(f"Process {proc.pid} terminated gracefully.")
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            logger.warning(f"Error while terminating process {proc.pid}: {e}")
