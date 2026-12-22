# Contributing to Akita Courier for MeshCore

## Report a problem or suggest a change

Open an [issue](https://github.com/AkitaEngineering/Akita-Courier-for-MeshCore/issues)
with the commands that reproduce the problem, the expected result and what
happened. Include your OS, Python version, `meshcore-courier --version`,
`python -m pip show meshcore tqdm`, radio firmware and connection type.
For transfer failures, include relevant output from both stations. Remove
private filenames, addresses and contact information from logs and screenshots.

For a new feature, describe the field workflow it would support. Documentation
corrections and tested examples are welcome.

## Set up a development checkout

Use Python 3.10 or newer. If you work from a fork, substitute your fork's URL.

```bash
git clone https://github.com/AkitaEngineering/Akita-Courier-for-MeshCore.git
cd Akita-Courier-for-MeshCore
git switch -c improve-status-reporting
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
meshcore-courier --version
```

On Windows, activate the environment with `.venv\Scripts\Activate.ps1`
in PowerShell.

## Run the checks

```bash
python -m flake8 .
python -m pytest -q --timeout=10
```

CI runs these checks on Python 3.10 and 3.12. The test suite uses temporary
configurations. [The companion integration test](tests/test_companion.py)
runs two CLI processes against the installed MeshCore client and two
simulated radios over local TCP. You can run it separately with
`python -m pytest -v tests/test_companion.py`.

## Submit a pull request

- Follow PEP 8 and keep blocking file operations off the asyncio event loop.
- Put CLI and application changes in [akita_courier_meshcore.py](akita_courier_meshcore.py),
  frame handling in [courier_protocol.py](courier_protocol.py) and MeshCore
  message encoding in [mesh_transport.py](mesh_transport.py).
- Add tests for behavior changes. Include coverage for existing configurations
  and peers if you change settings or the radio format.
- Keep the [README](README.md), [usage guide](docs/USAGE.md),
  [configuration guide](docs/CONFIGURATION.md) and
  [example settings](akita_courier_meshcore_config.json.example) in sync.
  Use sample data for screenshots and identify simulated connections.
- Push the branch and open a [pull request](https://github.com/AkitaEngineering/Akita-Courier-for-MeshCore/pulls).
  Describe the change, the checks you ran and any hardware you used.

See the [project license notice](LICENSE_NOTICE.md) and [GPLv3 text](LICENSE).
