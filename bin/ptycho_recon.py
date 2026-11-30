#!/usr/bin/env python3

"""Run one fold_slice / PtychoShelves reconstruction on a GPU.

Replaces the per-scan `srun ... matlab -batch run_<scan>` line of the old
sbatch file. Runs in the MATLAB Runtime container. Pegasus stages the compiled
reconstruction (app/build_app.sh), the scan's parameter file, the raw 4D-STEM
file and (optionally) the background / previous reconstruction into the job
directory; this wrapper lays them out the way the MATLAB template expects:

    <job dir>/
        ptycho_recon_app                           staged compiled app
        <scan>.json                                staged parameter file
        Background subtraction.mat                 -> staged background file
        Data/<scan folder>/scan_xN_yN.raw          staged raw file (deep LFN)
        Recon_files/<scan folder>/init_recon.mat   -> staged previous recon
        Recon_result/...                           (written by the app)

then runs the app in the job directory (the template's exp_dir) and packs
Recon_result/ into a single tarball for stage-out.
"""

import argparse
import glob
import logging
import os
import shutil
import stat
import subprocess
import sys
import tarfile

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# PtychoShelves catches its own errors, prints this and lets MATLAB exit 0
RECON_STOPPED = "Reconstruction stopped!"
# Diffraction data the template prepares for PtychoShelves; as large as the
# raw file, so it is not returned
DP_SUFFIX = "_dp.hdf5"


def link(src, dst):
    """Place a staged input where the MATLAB script looks for it."""
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    if os.path.lexists(dst):
        os.remove(dst)
    os.symlink(os.path.abspath(src), dst)
    logger.info(f"Linked {dst} -> {src}")


def tail(path, n=60):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return ""


def reconstruct(args, scan_name):
    """Lay out the inputs and run the app. Returns the job's exit code."""
    job_dir = os.getcwd()
    logger.info(f"Scan: {scan_name}  (job dir {job_dir})")

    # --- Lay out inputs where the template expects them -----------------
    # The raw file is already in place: its deep LFN is the path the template
    # reads, Data/<scan folder>/scan_xN_yN.raw
    if not os.path.isfile(args.raw):
        logger.error(f"Raw file not found at {args.raw}")
        return 1
    scan_folder = os.path.basename(os.path.dirname(args.raw))
    if args.bg_file:
        link(args.bg_file, "Background subtraction.mat")
    if args.init_recon:
        link(args.init_recon, os.path.join("Recon_files", scan_folder, "init_recon.mat"))

    # Kept with the results, as the rendered script used to be
    shutil.copy(args.params, os.path.join("Recon_result", os.path.basename(args.params)))

    # --- Run the app -----------------------------------------------------
    # Staging does not keep the execute bit
    app = os.path.abspath(args.app)
    os.chmod(app, os.stat(app).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = dict(os.environ)
    env.pop("DISPLAY", None)  # as `unset DISPLAY` in the sbatch file
    # The Runtime starts Qt when the template plots or saves images; with no
    # display Qt aborts the app ("no Qt platform plugin could be initialized")
    # unless it renders off screen
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Where the Runtime unpacks the app: per job, not the shared ~/.MathWorks
    env["MCR_CACHE_ROOT"] = os.path.join(job_dir, "mcr_cache")

    if shutil.which("nvidia-smi"):
        subprocess.run(["nvidia-smi", "-L"])

    # The MATLAB Runtime's libraries, for the app only: on LD_LIBRARY_PATH for
    # the whole container they replace system ones and break tools like curl
    runtime = env.get("MATLAB_RUNTIME", "/opt/matlabruntime/current")
    runtime_libs = [os.path.join(runtime, d, "glnxa64")
                    for d in ("runtime", "bin", "sys/os", "extern/bin")]
    env["LD_LIBRARY_PATH"] = ":".join(
        runtime_libs + ([env["LD_LIBRARY_PATH"]] if env.get("LD_LIBRARY_PATH") else []))

    cmd = [app, args.params]

    logger.info(f"Running: {' '.join(cmd)}")
    with open(args.log, "w") as log:
        result = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
    logger.info(f"App exited with {result.returncode}")

    if result.returncode != 0:
        print(tail(args.log), file=sys.stderr)
        return result.returncode

    # An exit code of 0 does not mean the reconstruction ran
    with open(args.log, errors="replace") as f:
        stopped = RECON_STOPPED in f.read()
    # The engines save sprintf([eng.fout 'Niter%d.mat']), and the templates set
    # eng.fout without a trailing slash: Full_run_Ndp_128Niter2000.mat
    iterations = glob.glob("Recon_result/**/*Niter[0-9]*.mat", recursive=True)
    if stopped or not iterations:
        reason = f"'{RECON_STOPPED}' in the MATLAB log" if stopped else "no *Niter<N>.mat written"
        logger.error(f"Reconstruction failed: {reason}")
        print(tail(args.log), file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Ptycho reconstruction (MATLAB Runtime, GPU)")
    parser.add_argument("--app", required=True, help="Compiled reconstruction (ptycho_recon_app)")
    parser.add_argument("--params", required=True, help="The scan's parameter file, <scan>.json")
    parser.add_argument("--raw", required=True,
                        help="Staged raw 4D-STEM file, Data/<scan folder>/scan_xN_yN.raw")
    parser.add_argument("--bg-file", default=None,
                        help="Staged 'Background subtraction.mat'")
    parser.add_argument("--init-recon", default=None,
                        help="Staged previous reconstruction (initial_probe=1)")
    parser.add_argument("--output-tar", required=True, help="Recon_result tarball")
    parser.add_argument("--log", required=True, help="MATLAB log file")
    args = parser.parse_args()

    scan_name = os.path.splitext(os.path.basename(args.params))[0]

    # Both outputs are always written, even when the reconstruction fails, so
    # that HTCondor returns whatever there is (a missing output file would
    # fail the transfer instead)
    for path in (args.log, args.output_tar):
        if os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
    open(args.log, "a").close()
    os.makedirs("Recon_result", exist_ok=True)

    status = 1
    try:
        status = reconstruct(args, scan_name)
    except Exception:
        logger.exception("Reconstruction failed")
    finally:
        # --- Package results, whatever they are ---------------------------
        logger.info(f"Packing Recon_result/ into {args.output_tar} (without *{DP_SUFFIX})")
        with tarfile.open(args.output_tar, "w:gz") as tar:
            tar.add("Recon_result", arcname=scan_name,
                    filter=lambda ti: None if ti.name.endswith(DP_SUFFIX) else ti)
        logger.info(f"Output: {args.output_tar}")

    sys.exit(status)


if __name__ == "__main__":
    main()
