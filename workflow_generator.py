#!/usr/bin/env python3

"""
Pegasus workflow generator for electron ptychography reconstruction.

Pegasus version of param_config_multislice.py: the same loop over scan folders
and "Ptycho parameters.xlsx" rows works out each scan's template values, but
writes them into Params/<scan>_Scan<n>.json instead of a copy of the template,
and instead of an sbatch line per scan it adds a Pegasus job:

    ptycho_recon (one per scan, all in parallel) - run the compiled
    reconstruction (app/build_app.sh) on the parameter file in the MATLAB
    Runtime container on one GPU, return Recon_result/ as a tarball

The execution site comes from the centrally hosted Pegasus site catalogs
(github.com/pegasushub/pegasus-site-catalogs, property
pegasus.catalog.site.repo.file); jobs are planned for the site "compute".
--site-catalog-file names the catalog; without it, the one set in
~/.pegasusrc is used.

Usage:
    ./workflow_generator.py --data-dir "/scratch/zhangych/Data/" \\
        --site-catalog-file usc-discovery.yml \\
        --container-image /project/<group>/matlab-runtime-R2025b.sif
"""

import argparse
import logging
import os
import re
import sys
from pathlib import Path

from Pegasus.api import *

from ptycho_params import MULTISLICE_HEADER, TEMPLATES, write_params

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Settings (edit here, as code_dir / sbatch settings in the old scripts)
# ----------------------------------------------------------------------
# User properties, where a hosted site catalog may already be set
PEGASUSRC = Path.home() / ".pegasusrc"
SITE_CATALOG_PROPERTY = "pegasus.catalog.site.repo.file"

RBF_XLSX = "config/rbf.xlsx"
# The compiled reconstruction (app/build_app.sh), staged to each job
APP = "app/build/ptycho_recon_app"

# As the old sbatch file: --cpus-per-task=4 --gpus-per-task=1
# --mem-per-gpu=40GB --time=4:00:00. The "gpu" tag picks the gpu x-tags
# profiles (e.g. a GPU queue) from the hosted site catalog.
RECON_RESOURCES = {"memory": "16 GB", "cores": 4, "gpus": 1, "runtime": 14400}
RECON_TAG = "gpu"

# The GPUs MATLAB R2025b supports natively (its CUDA 12.2): compute
# capability 5.0 to 9.0. On a newer one, e.g. a Blackwell (12.0) in the OSPool,
# gpuDevice fails ("higher compute capability ... than is natively supported")
# HTCondor matches only GPUs in this range (gpus_minimum/maximum_capability).
GPU_CAPABILITY = ("5.0", "9.0")

# Disk each job that runs in the MATLAB Runtime container asks for
# (pegasus diskspace, request_disk in HTCondor)
CONTAINER_DISKSPACE = "12 GB"

# Used in multislice mode when the sheet has no such columns
MULTISLICE_DEFAULTS = {
    "previous_object": 0, "regularization": 0.1, "thickness": 13, "Nlayers": 2,
}

COMPUTE_SITE = "compute"

# Sheet columns. The current sheets have 28 columns; a 32-column sheet also
# has the four multislice columns after initial_probe.
PARAM_HEADER = [
    "Date", "Sample", "ROI", "Tool", "Voltage", "Acqu_time",
    "Additional_identifider", "Conv_angle", "Camera_len", "Mag", "Defocus",
    "Screen_current", "Scan_rot", "Scan_size", "Scale",
    "Image_shear", "Resample_factor", "dScanXY", "Diff_pattern_size",
    "background_subtraction", "Niter", "Probe_states", "Probe_modes",
    "GPU_solver", "errmetric", "initial_probe",
]
TRAILING_HEADER = ["Result", "Notes"]
RBF_HEADER = ["voltage", "camera_len", "conv_angle", "rbf"]


# ----------------------------------------------------------------------
# Lookups (as in param_config_multislice.py)
# ----------------------------------------------------------------------
def get_rbf(rbf_df, voltage, camera_len, conv_angle):
    rbfs = rbf_df.loc[(rbf_df["voltage"] == voltage) & (rbf_df["camera_len"] == camera_len)
                      & (rbf_df["conv_angle"] == conv_angle)]
    if rbfs.shape[0] == 0:
        print(f"voltage({voltage}), camera_len({camera_len}), conv_angle({conv_angle}) combination not found")
    elif rbfs.shape[0] > 1:
        print(f"Multiple voltage({voltage}), camera_len({camera_len}), conv_angle({conv_angle}) combinations found")
    else:
        return rbfs.iloc[0]["rbf"]


def get_ADU(voltage):
    if voltage == 80:
        return 151
    elif voltage == 200:
        return 393
    elif voltage == 300:
        return 591
    else:
        print(f"Voltage({voltage}) not found, ADU not defined!")


def get_alpha0(conv_angle):
    if conv_angle == 18:
        return 18.44
    elif conv_angle == 25.2:
        return 24.92
    elif conv_angle == 36:
        return 36.4
    elif conv_angle == 54:
        return 55.45
    else:
        print(f"Conv_angle({conv_angle}) not found, alpha0 not defined!")


def get_scan_step_size(mag, N_scan_x):
    if mag == 5.1:
        return 1.182 / N_scan_x * 128
    elif mag == 7.2:
        return 0.839 / N_scan_x * 128
    elif mag == 10:
        return 0.605 / N_scan_x * 128
    elif mag == 14.5:
        return 0.429 / N_scan_x * 128
    elif mag == 20.5:
        return 0.297 / N_scan_x * 128
    elif mag == 29:
        return 0.208 / N_scan_x * 128
    elif mag == 41:
        return 0.147 / N_scan_x * 128
    else:
        print(f"mag({mag}) not found, scan_step_size not defined!")


class PtychoWorkflow:
    """One ptycho_recon job per (scan folder, spreadsheet row)."""

    wf = None
    sc = None
    tc = None
    rc = None
    props = None

    dagfile = None
    wf_dir = None
    shared_scratch_dir = None
    local_storage_dir = None
    wf_name = "ptycho"

    def __init__(self, args, dagfile="workflow.yml"):
        self.dagfile = dagfile
        self.wf_dir = str(Path(__file__).parent.resolve())
        self.shared_scratch_dir = os.path.join(self.wf_dir, "scratch")
        self.local_storage_dir = os.path.join(self.wf_dir, "output")
        self.params_dir = os.path.join(self.wf_dir, "Params")
        self.args = args

    def write(self):
        """Write all catalogs and workflow to files."""
        if self.sc is not None:
            self.sc.write()
        self.props.write()
        self.rc.write()
        self.tc.write()
        self.wf.write(file=self.dagfile)

    def plan_and_submit(self, submit_dir="submit"):
        """pegasus-plan --submit the written workflow, with the catalogs and
        properties written next to it in the current directory."""
        self.wf.plan(
            dir=submit_dir,
            sites=[self.args.execution_site_name],
            output_sites=["local"],
            submit=True,
            verbose=1,
        )
        return self.wf.braindump.submit_dir

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    def create_pegasus_properties(self):
        self.props = Properties()
        self.props["pegasus.transfer.threads"] = "16"
        self.props["dagman.retry"] = "1"
        # Download the compute site from the hosted site catalogs
        self.props[SITE_CATALOG_PROPERTY] = self.args.site_catalog_file
        # Symlink the container image into each job instead of copying it. Only
        # the image is linked: the job's input files are still copied, as the
        # container sees only the job directory.
        self.props["pegasus.transfer.links"] = "true"

    # ------------------------------------------------------------------
    # Site Catalog — only the submit host; "compute" is downloaded
    # ------------------------------------------------------------------
    def create_sites_catalog(self):
        self.sc = SiteCatalog()

        local = Site("local").add_directories(
            Directory(
                Directory.SHARED_SCRATCH, self.shared_scratch_dir
            ).add_file_servers(
                FileServer("file://" + self.shared_scratch_dir, Operation.ALL)
            ),
            Directory(
                Directory.LOCAL_STORAGE, self.local_storage_dir
            ).add_file_servers(
                FileServer("file://" + self.local_storage_dir, Operation.ALL)
            ),
        )

        self.sc.add_sites(local)

    # ------------------------------------------------------------------
    # Transformation Catalog
    # ------------------------------------------------------------------
    def create_transformation_catalog(self, exec_site_name=COMPUTE_SITE):
        self.tc = TransformationCatalog()

        # The MATLAB Runtime image (container/apptainer.def), already on the
        # workers' shared filesystem: linked into each job, not staged. Pegasus
        # adds --nv for the GPU itself, as the job requests gpus.
        runtime = Container(
            "matlab_runtime",
            Container.SINGULARITY,
            image="file://" + self.args.container_image,
            image_site=exec_site_name,
            bypass_staging=True,
        ).add_pegasus_profile(diskspace=CONTAINER_DISKSPACE)
        self.tc.add_containers(runtime)

        ptycho_recon = Transformation(
            "ptycho_recon",
            site=exec_site_name,
            pfn=os.path.join(self.wf_dir, "bin/ptycho_recon.py"),
            is_stageable=True,
            container=runtime,
        ).add_pegasus_profile(**RECON_RESOURCES)
        ptycho_recon.add_profiles(Namespace.CONDOR, key="gpus_minimum_capability",
                                  value=GPU_CAPABILITY[0])
        ptycho_recon.add_profiles(Namespace.CONDOR, key="gpus_maximum_capability",
                                  value=GPU_CAPABILITY[1])
        self.tc.add_transformations(ptycho_recon)

    # ------------------------------------------------------------------
    # Replica Catalog — per-scan files are added in create_workflow()
    # ------------------------------------------------------------------
    def create_replica_catalog(self):
        self.rc = ReplicaCatalog()

        # One compiled app for all scans
        self.app = File(os.path.basename(APP))
        self.rc.add_replica("local", self.app, "file://" + self.args.app)

        self.bg_file = None
        bg_path = self.args.bg_file
        if os.path.isfile(bg_path):
            self.bg_file = File("background_subtraction.mat")
            self.rc.add_replica("local", self.bg_file, "file://" + bg_path)

    # ------------------------------------------------------------------
    # Workflow DAG — the loop of param_config_multislice.py
    # ------------------------------------------------------------------
    def create_workflow(self):
        import pandas as pd

        self.wf = Workflow(self.wf_name, infer_dependencies=True)
        main_dir = self.args.data_dir
        mode = self.args.mode
        os.makedirs(self.params_dir, exist_ok=True)

        # Step 1: read table header
        param_df = pd.read_excel(self.args.params_xlsx)
        multislice_cols = param_df.shape[1] == len(PARAM_HEADER + MULTISLICE_HEADER + TRAILING_HEADER)
        param_df.columns = (PARAM_HEADER + (MULTISLICE_HEADER if multislice_cols else [])
                            + TRAILING_HEADER)[:param_df.shape[1]]
        rbf_df = pd.read_excel(os.path.join(self.wf_dir, RBF_XLSX), names=RBF_HEADER)

        # Only folders whose name starts with a number (the Acqu. Time) are scans
        scan_folders = [f for f in next(os.walk(main_dir))[1] if f.split("_")[0].isdigit()]

        for scan_folder in sorted(scan_folders):
            acqu_time = int(scan_folder.split("_")[0])
            scans = param_df.loc[param_df["Acqu_time"] == acqu_time].reset_index()

            if scans.shape[0] == 0:
                print(f"No scans found in the Ptycho parameters.xlsx for scan: {scan_folder}")
                continue

            for index, row in scans.iterrows():
                scan_number = index + 1
                scan_folder_formatted = re.sub(r"\+", "_plus", scan_folder)
                scan_folder_formatted = re.sub("-", "_minus", scan_folder_formatted)
                scan_folder_formatted = re.sub(r"\.", "pt", scan_folder_formatted)
                job_id = f"{scan_folder_formatted}_Scan{scan_number}"

                if pd.isna(row["Scan_size"]):
                    print(f"{job_id}: Scan size is empty, skipped")
                    continue

                # Step 2: read table content
                values = {
                    "rot_ang": row["Scan_rot"],
                    "camera_len": row["Camera_len"],
                    "dScanX": row["dScanXY"],
                    "dScanY": row["dScanXY"],
                    "data_dir": scan_folder,
                    "N_scan_x": int(row["Scan_size"]),
                    "N_scan_y": int(row["Scan_size"]),
                    "voltage": row["Voltage"],
                    "ADU": get_ADU(row["Voltage"]),
                    "alpha0": get_alpha0(row["Conv_angle"]),
                    "rbf": get_rbf(rbf_df, row["Voltage"], row["Camera_len"], row["Conv_angle"]),
                    "scan_step_size": get_scan_step_size(row["Mag"], int(row["Scan_size"])),
                    # (an empty Sample/ROI cell is NaN; use "" like an empty string)
                    "data_descriptor": re.sub(r"[\W]+", "_", "" if pd.isna(row["Sample"]) else str(row["Sample"]))
                    + "_" + re.sub(r"[\W]+", "_", "" if pd.isna(row["ROI"]) else str(row["ROI"])),
                    "mag": row["Mag"],
                    "scan_number": scan_number,
                    "resample_factor": row["Resample_factor"],
                    "defocus": row["Defocus"],
                    "background_subtraction": int(row["background_subtraction"]),
                    "Niter": row["Niter"],
                    "Np_crop_pad": [row["Diff_pattern_size"], row["Diff_pattern_size"]],
                    "Nprobe": row["Probe_states"],
                    "variable_probe_modes": row["Probe_modes"],
                    "GPU_solver": row["GPU_solver"],
                    "errmetric": row["errmetric"],
                    "initial_probe": int(row["initial_probe"]),
                }
                if mode == "multislice":
                    for col in MULTISLICE_HEADER:
                        values[col] = row[col] if multislice_cols else MULTISLICE_DEFAULTS[col]

                if any(values[v] is None for v in ("ADU", "alpha0", "rbf", "scan_step_size")):
                    print(f"{job_id}: skipped (see message above)")
                    continue

                raw_name = f"scan_x{values['N_scan_x']}_y{values['N_scan_y']}.raw"
                raw_path = os.path.join(main_dir, scan_folder, raw_name)
                if not os.path.isfile(raw_path):
                    print(f"{job_id}: {raw_path} not found, skipped")
                    continue
                if values["background_subtraction"] == 1 and self.bg_file is None:
                    print(f"{job_id}: background_subtraction=1 but "
                          f"{self.args.bg_file} not found (use --bg-file), skipped")
                    continue

                # Step 3: write the values (was: replaced in a copy of the template)
                params_path = os.path.join(self.params_dir, f"{job_id}.json")
                write_params(params_path, mode, values)

                # Step 4: add the reconstruction job (was: a line in the sbatch file)
                self._add_recon_job(job_id, scan_folder, params_path, raw_path,
                                    raw_name, values)

        print(f"{len(self.wf.jobs)} jobs added, parameter files in {self.params_dir}/")

    def _add_recon_job(self, job_id, scan_folder, params_path, raw_path, raw_name, values):
        params = File(os.path.basename(params_path))
        # Deep LFN: Data/<scan folder>/scan_xN_yN.raw is exactly where the
        # template reads it (<exp_dir>/Data/<data_dir>/), so Pegasus places it
        # there in the job directory. It is also unique across scans; rows
        # sharing an Acqu. Time (Scan1, Scan2) share the same raw file.
        raw = File(f"Data/{scan_folder}/{raw_name}")
        recon_tar = File(f"{job_id}/{job_id}_recon.tar.gz")
        matlab_log = File(f"{job_id}/{job_id}_matlab.log")

        self.rc.add_replica("local", params, "file://" + params_path)
        self.rc.add_replica("local", raw, "file://" + raw_path)

        job = (
            Job("ptycho_recon", _id=f"recon_{job_id}", node_label=f"recon_{job_id}")
            .add_pegasus_profile(tag=RECON_TAG)
            .add_args("--app", self.app, "--params", params, "--raw", raw,
                      "--output-tar", recon_tar, "--log", matlab_log)
            .add_inputs(self.app, params, raw)
            .add_outputs(recon_tar, matlab_log, stage_out=True, register_replica=False)
        )

        if values["background_subtraction"] == 1:
            job.add_args("--bg-file", self.bg_file).add_inputs(self.bg_file)

        if values["initial_probe"] == 1:
            # The template loads the single .mat in Recon_files/<scan folder>/
            recon_dir = os.path.join(self.args.data_dir, "Recon_files", scan_folder)
            mats = [f for f in os.listdir(recon_dir) if f.endswith(".mat")]
            init_recon = File(f"{job_id}_init_recon.mat")
            self.rc.add_replica("local", init_recon,
                                "file://" + os.path.join(recon_dir, mats[0]))
            job.add_args("--init-recon", init_recon).add_inputs(init_recon)

        self.wf.add_jobs(job)


# ======================================================================
# main() — CLI argument parsing
# ======================================================================
def user_site_catalog():
    """The hosted site catalog set in ~/.pegasusrc, or None."""
    if not PEGASUSRC.is_file():
        return None
    try:
        return Properties.load(str(PEGASUSRC))[SITE_CATALOG_PROPERTY] or None
    except KeyError:
        return None


def main():
    parser = argparse.ArgumentParser(
        description="Generate a Pegasus workflow that reconstructs every scan "
                    "of a ptychography experiment (fold_slice / PtychoShelves).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --data-dir /scratch/zhangych/Data/ --site-catalog-file usc-discovery.yml \\
      --container-image /project/<group>/matlab-runtime-R2025b.sif
  %(prog)s --data-dir /scratch/zhangych/Data/ --site-catalog-file usc-discovery.yml \\
      --container-image /project/<group>/matlab-runtime-R2025b.sif --mode singleslice

The workflow is planned and submitted (pegasus-plan --submit) once written;
--no-submit only writes it.
""",
    )

    # --- Standard Pegasus arguments ---
    parser.add_argument("-s", "--skip-sites-catalog", action="store_true",
                        help="Skip site catalog creation")
    parser.add_argument("-e", "--execution-site-name", metavar="STR", type=str,
                        default=COMPUTE_SITE,
                        help=f"Execution site name (default: {COMPUTE_SITE})")
    parser.add_argument("-o", "--output", metavar="STR", type=str,
                        default="workflow.yml",
                        help="Output file (default: workflow.yml)")
    parser.add_argument("--submit-dir", metavar="DIR", default="submit",
                        help="pegasus-plan --dir: where the planned workflow goes "
                             "(default: submit)")
    parser.add_argument("--no-submit", action="store_true",
                        help="Only write the workflow and catalogs, without planning "
                             "and submitting it (e.g. for run_manual.sh)")

    # --- Workflow-specific arguments ---
    parser.add_argument("--data-dir", required=True,
                        help='Experiment folder: scan folders, "Ptycho parameters.xlsx", '
                             '"Background subtraction.mat"')
    parser.add_argument("--site-catalog-file", default=None,
                        help="Hosted site catalog (pegasushub/pegasus-site-catalogs conf/), "
                             "e.g. access-pegasus.yml, usc-discovery.yml. Required "
                             f"unless {SITE_CATALOG_PROPERTY} is set in {PEGASUSRC}")
    parser.add_argument("--container-image", required=True,
                        help="MATLAB Runtime image (container/apptainer.def) on the "
                             "workers' shared filesystem, of the release the app was "
                             "compiled with")
    parser.add_argument("--app", default=None,
                        help=f"Compiled reconstruction, from app/build_app.sh (default: {APP})")
    parser.add_argument("--bg-file", default=None,
                        help='Background file (default: <data-dir>/"Background subtraction.mat")')
    parser.add_argument("--mode", choices=sorted(TEMPLATES), default="multislice",
                        help="MATLAB template to use (default: multislice)")

    args = parser.parse_args()

    # --- Input validation ---
    if not args.site_catalog_file:
        args.site_catalog_file = user_site_catalog()
        if not args.site_catalog_file:
            parser.error(f"--site-catalog-file is required: no {SITE_CATALOG_PROPERTY} "
                         f"in {PEGASUSRC}")
        logger.info(f"Hosted site catalog from {PEGASUSRC}: {args.site_catalog_file}")
    args.data_dir = os.path.abspath(args.data_dir)
    args.params_xlsx = os.path.join(args.data_dir, "Ptycho parameters.xlsx")
    args.bg_file = os.path.abspath(
        args.bg_file or os.path.join(args.data_dir, "Background subtraction.mat"))
    if not os.path.isfile(args.bg_file):
        logger.warning(f"No background file at {args.bg_file}; scans with "
                       "background_subtraction=1 will be skipped (use --bg-file)")
    if not os.path.isfile(args.params_xlsx):
        parser.error(f"not found: {args.params_xlsx}")
    args.app = os.path.abspath(args.app or Path(__file__).parent.resolve() / APP)
    if not os.path.isfile(args.app):
        parser.error(f"not found: {args.app} (build it with app/build_app.sh)")
    # A path on the workers, so it is not checked here
    if not os.path.isabs(args.container_image):
        parser.error(f"--container-image must be an absolute path on the workers: "
                     f"{args.container_image}")

    logger.info("=" * 70)
    logger.info("PTYCHO WORKFLOW GENERATOR")
    logger.info("=" * 70)
    logger.info(f"Working in {args.data_dir} ({args.mode})")
    logger.info(f"Execution site: {args.execution_site_name} "
                f"(hosted catalog {args.site_catalog_file})")
    logger.info(f"Output file: {args.output}")
    logger.info("=" * 70)

    try:
        workflow = PtychoWorkflow(args, dagfile=args.output)

        workflow.create_pegasus_properties()

        if not args.skip_sites_catalog:
            workflow.create_sites_catalog()

        workflow.create_transformation_catalog(exec_site_name=args.execution_site_name)
        workflow.create_replica_catalog()
        workflow.create_workflow()
        if not workflow.wf.jobs:
            sys.exit("Error: no scans to reconstruct.")
        workflow.write()

        logger.info(f"Workflow written to {args.output}")
        if args.no_submit:
            logger.info(
                f"Not submitted (--no-submit). To submit: pegasus-plan --submit "
                f"--dir {args.submit_dir} --sites {args.execution_site_name} "
                f"--output-sites local {args.output}"
            )
            return

        submit_dir = workflow.plan_and_submit(args.submit_dir)
        logger.info(f"Workflow submitted: {submit_dir}")
        logger.info(f"Monitor: pegasus-status -l {submit_dir}")

    except Exception as e:
        logger.error(f"Failed to generate or submit the workflow: {e}")
        # pegasus-plan's own output (PegasusClientError)
        if getattr(e, "output", None):
            logger.error(e.output)
        import traceback

        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
