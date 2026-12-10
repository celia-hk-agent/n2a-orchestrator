from types import SimpleNamespace

from n2a_orchestrator.scenario import ScenarioScheduler


def test_scheduler_orders_service_due_times_with_followups_and_clamps_past_due():
    operations = SimpleNamespace(travel_next_due=lambda state: 120,
                                 commerce_next_ride=lambda state: 110,
                                 accounts_next_settlement=lambda state: 140,
                                 npc_next_due=lambda state: None)
    scheduler = ScenarioScheduler(None, operations)
    assert scheduler.source_time({'time': 100}) == 110
    state = {'time': 100, 'followups': [{'status': 'scheduled', 'dueAt': 105},
                                       {'status': 'cancelled', 'dueAt': 101}]}
    assert scheduler.source_time(state) == 105
    state['time'] = 115
    assert scheduler.source_time(state) == 115


def test_scheduler_has_no_background_time_when_no_source_is_due():
    operations = SimpleNamespace(travel_next_due=lambda state: None,
                                 commerce_next_ride=lambda state: None,
                                 accounts_next_settlement=lambda state: None,
                                 npc_next_due=lambda state: None)
    assert ScenarioScheduler(None, operations).source_time({'time': 100}) is None
