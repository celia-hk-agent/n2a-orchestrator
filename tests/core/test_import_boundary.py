import subprocess
import sys


def test_installed_core_does_not_import_service_harbor_or_connectors():
    code = '''
import sys
from n2a_orchestrator.agent_loop import AgentTurnLoop
from n2a_orchestrator.scenario import ScenarioScheduler
from n2a_orchestrator.world import WorldOperations
assert callable(AgentTurnLoop.run) and callable(ScenarioScheduler.deliver)
assert not any(name.split('.')[0] in {'harbor', 'n2a_service', 'integrations'} for name in sys.modules)
'''
    subprocess.run([sys.executable, '-I', '-c', code], check=True)
