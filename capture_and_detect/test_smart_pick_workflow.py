"""Observed neighbour selection through the real UI session and all failover roles.

The gateway fixture intercepts every request; camera observations are scripted.
"""

import copy

import pytest

from pick_order import web_neighbours
from test_between_cup_grid import CLEAR, observed_scene
from test_cup_selection import detection, inventory
from test_failover_workflow import rig, start
from test_queued_robot_client import gateway


def scene(rig, sequence, sources, *, unsafe=()):
    value = observed_scene(rig.grid, sequence, sources, CLEAR)
    objects = []
    for pixel, x in sources:
        whole = detection('CUP', pixel, x=x)
        base = detection('CUP BASE', pixel, x=x)
        base['diameter_mm'] = 80 if x == 400 else 50
        objects.extend((whole, base))
    value['cups'] = inventory(capture=f'frame-{sequence}', sequence=sequence, objects=objects)['cups']
    for cup in value['cups']:
        if cup['x'] in unsafe:
            # Keep selectable=True to cover older capture adapters which expose
            # grip safety separately from coordinate eligibility.
            cup['grip_safe'] = False
    return value, 100 + sequence


def test_preview_uses_all_source_neighbours_and_excludes_unsafe_grips(rig):
    rig.capture.return_value = scene(rig, 10, [(100, 450), (200, 500), (300, 680)], unsafe=(680,))
    observed = rig.session.scan()
    observed['cups'][1].update(selectable=False, blocked_reason='Depth unavailable')
    assert web_neighbours(observed['cups'][0], observed['cups']) == 1
    grid_before = rig.grid.path.read_bytes()
    cups_before = copy.deepcopy(observed['cups'])
    preview = rig.session.preview_batch(capture_id='frame-10')
    assert preview['cup_ids'] == [1]
    assert rig.grid.path.read_bytes() == grid_before
    assert observed['cups'] == cups_before
    assert rig.gateway.submissions == []


@pytest.mark.parametrize('role,priority', [('primary', 300), ('secondary', 200), ('tertiary', 100)])
def test_every_role_reorders_from_fresh_scene_after_each_complete_cup(rig, role, priority):
    # The isolated third cup wins despite later detection order. After picking
    # it, a new source appears and the old middle cup now has fewer neighbours
    # than cup 1. Cup 1 then disappears; it must never be picked from stale data.
    initial = [(100, 450), (200, 500), (300, 680)]
    rig.capture.return_value = scene(rig, 10, initial)
    rig.session.scan()
    assert rig.session.preview_batch(capture_id='frame-10')['cup_ids'] == [3, 1, 2]
    start(rig)
    rig.gateway.client_id, rig.gateway.priority = role, priority
    rig.coordinator.role = rig.runner.role = role
    frames = iter([(11, initial), (12, [(100, 450), (200, 500), (400, 400)]),
                   (13, [(400, 400)]), (14, [])])
    observed_at = []
    def capture(purpose):
        sequence, sources = next(frames)
        observed_at.append((purpose, len(rig.gateway.submissions)))
        return scene(rig, sequence, sources)
    rig.capture.side_effect = capture
    rig.runner.resume('batch-one')
    submissions = rig.gateway.submissions
    picked = [step['body']['points'][-1]['x'] for submission in submissions
              for step in submission['steps'] if step['name'].endswith('_approach_cup')]
    assert picked == [680, 500, 400]
    descents = [step['body']['points'][-1] for submission in submissions
                for step in submission['steps'] if step['name'].endswith('_approach_cup')]
    # These workflow fixtures explicitly have no tray. The isolated first cup
    # keeps the default axis; the crowded middle cup turns away from neighbours.
    assert [point['rz'] for point in descents] == [180, 270, 180]
    openings = [step['body']['position'] for submission in submissions for step in submission['steps']
                if step['name'].endswith('_left_open')]
    assert openings == [7.5, 7.5, 22.5]  # 50+40, 50+40, then newly observed 80+40 mm aperture.
    take_openings = [step['body'] for submission in submissions for step in submission['steps']
                     if step['name'].endswith('_right_open')]
    assert take_openings == [{'arm': 'right', 'action': 'move', 'position': 12.5}] * 3
    assert observed_at == [('scan', 0), ('between_cups_grid', 1),
                           ('between_cups_grid', 2), ('between_cups_grid', 3)]
    assert rig.coordinator.state()['run']['phase'] == 'complete'
    assert len(submissions) == 5  # Three full cup queues, then the two measured Homes.
    assert not rig.session.recovery.required()


@pytest.mark.parametrize('role,priority', [('primary', 300), ('secondary', 200), ('tertiary', 100)])
def test_every_role_skips_an_unsafe_grip_in_fresh_takeover_scan(rig, role, priority):
    start(rig)
    rig.gateway.client_id, rig.gateway.priority = role, priority
    rig.coordinator.role = rig.runner.role = role
    rig.capture.side_effect = [scene(rig, 10, [(100, 450), (300, 680)], unsafe=(680,)),
                               scene(rig, 11, [(300, 680)], unsafe=(680,))]
    rig.runner.resume('batch-one')
    picked = [step['body']['points'][-1]['x'] for submission in rig.gateway.submissions
              for step in submission['steps'] if step['name'].endswith('_approach_cup')]
    assert picked == [450]
    assert len(rig.gateway.submissions) == 1
    assert rig.session.batch_progress['completion_reason'] == 'no_pickable_cups'
    assert rig.coordinator.state()['run']['phase'] == 'complete'
    assert not rig.session.recovery.required()
