# N2A orchestrator

The core package owns the serial Agent turn loop and scenario scheduling policy.
It uses only the Python standard library. The service supplies transaction and
business operations through `SchedulerHost` and `WorldOperations`.

```sh
python -m pip install '.[test]'
python -m pytest tests/core
```

Agent session adapters, tool bridges, Hermes plugins and the N2A Harbor driver
also belong here. They retain their `integrations.*` import paths. The core never
imports these adapters or Harbor.

```sh
# Native tool and session-evidence checks need the lightweight service contracts.
python -m pip install ../n2a-services
python -m pip install '.[tools,test]'
python -m pytest tests/peer

# Harbor comes from the compatible Harbor checkout. Do not substitute upstream
# Harbor until its public ScenarioTrial/interaction interfaces are available.
python -m pip install ../harbor
python -m pip install '.[harbor]'
python -m pytest tests/harbor
```

The Harbor extra requires Python 3.12 or newer.

`integrations.harbor.n2a_driver.N2ADriver` implements Harbor's public
`InteractionDriver` contract. It configures and drives the selected native
Agent, using public environment, interaction and ACP session APIs. Harbor owns
container lifecycle and ScenarioTrial. The workspace owns task export and
launch configuration. This package has no workspace launcher dependency.

The external planner is optional. Install `.[planner]` to run
`python -m n2a_orchestrator.event_schedule_worker`. It needs service validation
contracts and the Claude Agent SDK. Its token only grants planner claim/submit.

The core tests exercise turn admission, completion and failure fencing. Peer
tests exercise native session evidence and closed-run races with installed
service contracts. Full task execution, Docker and real models are workspace
integration checks and are not implied by passing this repository's tests.

`n2a/agent` retains the earlier browser Agent bridge and Vite relay for source
compatibility. It depends on phone OS/App APIs and is validated by the workspace
frontend checks. It is not imported by the Python core or Harbor. New native
Agent sessions use the Python adapters above.

`n2a/scripts/dev` preserves the earlier MobileGym HTTP client and Hermes Gateway
tools as source-only compatibility utilities. They are excluded from the wheel
and the default workspace runtime. Run their optional contract checks with:

```sh
python -m pip install ruamel.yaml
PYTHONPATH=n2a python -m pytest tests/legacy -k 'not real_native_hermes_plugin'
```

The additional native plugin discovery test requires a separately installed
Hermes checkout and its dependencies. Set `MOBILEGYM_HERMES_SOURCE` and run the
full `tests/legacy` suite with that Python environment. It exercises plugin
registration and a local fixture HTTP server. It makes no model call.

See [NOTICE](NOTICE) for the original source baseline.
