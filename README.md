# webmo-python
A Python-based interface to WebMO

## Rendering images outside Jupyter

`display_job_property()` shows WebMO's molecule, orbital, surface and spectrum views inside a Jupyter
notebook. `render_job_property()` produces the same images from any Python script, using WebMO's
viewers in a headless browser. It needs WebMO 24 or later and an optional dependency:

```bash
pip install 'webmo[render]'
python -m playwright install chromium
```

On Linux, Chromium also needs some system libraries. On Debian/Ubuntu, run
`python -m playwright install-deps chromium`. On RHEL/Rocky/Fedora, install them with dnf,
e.g. `dnf install mesa-libgbm libdrm nss atk`.

```python
from webmo import WebMOREST

rest = WebMOREST("https://server/cgi-bin/webmo/rest.cgi", "alice")
rest.render_job_property(123, "mo", "homo.png", property_index=12, width=600, height=600)
rest.render_job_property(123, "ir_spectrum", "ir.png")
png_bytes = rest.render_job_property(123, "esp")
```

The browser starts on the first call and is reused for later ones, so rendering many images is
fast; `rest.close_renderer()` shuts it down. `render_job_property()` is synchronous and cannot be
used inside a Jupyter notebook; use `await rest.display_job_property(...)` there.

## Estimating run time

`estimate_job()` gives the CPU-time estimate shown on WebMO's job submission page, and its
recommendations for density fitting and direct SCF. It is a port of WebMO's `cpu_estimate.js`
and uses the server's current timing data, which WebMO 26 and later provide; with an older
server, it raises `webmo.UnsupportedServerError`. It takes the same template and variables as
`generate_input()`, and the same `queue`, `nodes` and `ppn` as `submit_job()`.

```python
from webmo import WebMOREST

rest = WebMOREST("https://server/cgi-bin/webmo/rest.cgi", "alice")
template = rest.get_templates("orca")["Optimize + Vib Freq"]
variables = {"geometry": xyz, "method": "B3LYP", "basisSet": "def2-TZVP", "nproc": 8}
result = rest.estimate_job(template, variables, nodes=1, ppn=8)
print(result["formatted"])   # e.g. "~20-40 minutes", or "unknown" (see result["unknown_reason"])
print(result["recommend"])   # e.g. {"densityFitting": "on", "directSCF": "on"}

variables.update(result["recommend"])
job = rest.submit_job("caffeine", rest.generate_input(template, variables), "orca", nodes=1, ppn=8)
```

Recommendations are made only for settings not already in `variables`. Without `nodes` and
`ppn`, the cores come from the template's own variables (`nodes`/`ppn`, or `nproc`), else 1. For
a coordinate scan, pass `scan_points` (and `scan_optimized=True` for relaxed scans). WebMO
estimates common job types, methods and basis sets, for elements up to krypton; otherwise
`result["seconds"]` is -1. The timing data is fetched once per `WebMOREST` object.

## Molecular dynamics

WebMO 27 (Enterprise or Cloud) runs classical molecular dynamics with GROMACS and Tinker. An MD
project is a chain of jobs, each from one of the engine's templates: **MD Equilibrate** builds and
equilibrates the system from a structure, **MD Production** continues it, and **MD Analyze
Trajectory** analyzes a production run. WebMO gives no run-time estimate for MD jobs.

A GROMACS Equilibrate job takes the structure as a PDB file, with `submit_job(structure=...)`.
`util.pdb_from_id()` fetches one from the RCSB Protein Data Bank; mmCIF files are not accepted
(very large entries are mmCIF only: convert them to PDB first). A force field has no parameters for
ligands, so leave them out with the `removeResidues` variable (and `removeChains` for chains it
can't model); `util.pdb_contents()` lists the structure's chains and HETATM residues.

```python
from webmo import WebMOREST, util

rest = WebMOREST("https://server/cgi-bin/webmo/rest.cgi", "alice")
templates = rest.get_templates("gromacs")

pdb = util.pdb_from_id("1a3n")
print(util.pdb_contents(pdb)["hetero"])     # {'HEM': 4, 'HOH': 451}
equilibrate = rest.generate_input(templates["MD Equilibrate"], {"removeResidues": "HEM"})
job = rest.submit_job("hemoglobin", equilibrate, "gromacs", ppn=8, structure=pdb)
rest.wait_for_job(job)

production = rest.generate_input(templates["MD Production"], {"simTime": "1000"})   # ps
run = rest.submit_job("hemoglobin 1 ns", production, "gromacs", ppn=8, checkpoint_job=job)
```

Omitted template variables take the listing's defaults, including the force field's own settings
(cutoffs, electrostatics, time step). A Production or Analyze job continues the job given as
`checkpoint_job`; WebMO refuses it (HTTP 422, with the reason) if that job has no saved system.

An MD job's results (`get_job_results`) hold `properties.molecular_dynamics`: the system, the
stages, the simulated time, the performance, the diffusion constant of a liquid, the output files,
and every plotted series (energies, RMSD, RMSF, RDF, ...) by column:

```python
results = rest.get_job_results(run)
summary = util.get_md_summary(results)       # everything but the series' data
print(summary["simulated_time"], list(summary["series"]))
energies = util.get_md_series(results, "energies")
temperature = energies["columns"]["temperature"]   # energies["units"]["temperature"] == "K"
frame = util.get_md_series(results, "energies", as_dataframe=True)   # needs pandas
```

A series of more than 10,000 rows comes with every n-th row (`every`); the job's CSV files, in
its archive (`get_job_archive`), have them all.

## Sessions and credentials

`WebMOREST(base_url, username, password)` logs in and creates a REST session, by default for 24 hours.
On WebMO 27 Enterprise, a client may ask for a longer, labelled session, which the user can see and
revoke on the Connected Apps tab of Edit User; the server caps its length at the administrator's
"Maximum REST session length (days)":

```python
rest = WebMOREST(base_url, "alice", password, expiration=90 * 24, label="My script")
print(rest.expires)  # the session's expiration time (Unix time)
```

The session credentials are sent in `X-WebMO-Username` / `X-WebMO-Token` request headers when the
server supports them (WebMO 27 and later), so they don't appear in URLs or web server logs; with older
servers they are sent as URL parameters. This is checked once, on the first request; pass
`auth_headers=False` to always use URL parameters.
