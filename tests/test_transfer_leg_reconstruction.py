"""M7 补传乱序下的「一程还原」回归测试。

覆盖运营约定：迟到扫描归回所属程、已完成交接不再打开、二次离站重新计时、
新一程序号重新计数、同程重复上传只算一次、封条只认本程离站后到站仓复检、
箱数不齐不得进入可借结果。
"""

from types import SimpleNamespace
import unittest

from propreturn.model import Candidate, Request
from propreturn.transfer_clock.contracts import Cohort
from propreturn.transfer_verification.service import assess, validate
from propreturn.transfer_verification.transfer_verification_rules import (
    reconstruct_legs,
    settings,
)


DISPATCH_A = {'sequence': 1, 'timestamp': 1000, 'event': 'dispatch', 'depot': 'dock-a'}
ARRIVE_A = {'sequence': 2, 'timestamp': 1100, 'event': 'arrive', 'depot': 'dock-a'}
INSPECT_A = {'sequence': 3, 'timestamp': 1200, 'event': 'inspect', 'depot': 'dock-a'}

DISPATCH_B = {'sequence': 1, 'timestamp': 21000, 'event': 'dispatch', 'depot': 'dock-a'}
ARRIVE_B = {'sequence': 2, 'timestamp': 21500, 'event': 'arrive', 'depot': 'dock-b'}
INSPECT_B = {'sequence': 3, 'timestamp': 22000, 'event': 'inspect', 'depot': 'dock-b'}

TWO_LEGS = [DISPATCH_A, ARRIVE_A, INSPECT_A, DISPATCH_B, ARRIVE_B, INSPECT_B]
AT = 23000


def run_assess(scans, at=AT, depot='dock-b', attributes=None, policy=None):
    attrs = {'custody_scans': scans}
    if attributes:
        attrs.update(attributes)
    row = {'key': 'leg-item', 'revision': 1, 'attributes': attrs, 'facets': {}}
    candidate = Candidate('leg-item', row, 1.0)
    facets = {'depot': depot} if depot else {}
    query = Request.parse({'query': '折叠月台', 'at': at, 'request_id': 'leg-test',
                           'facets': facets})
    snapshot = SimpleNamespace(policy=policy or {})
    return assess(snapshot, query, [candidate], Cohort())


def operator_witness(accepted):
    evidence = [line for line in accepted[0].evidence if line['type'] == 'operator_check']
    assert len(evidence) == 1, evidence
    return evidence[0]


class TestLegReconstruction(unittest.TestCase):
    def book(self, scans, policy=None, at=AT):
        raw = policy or {}
        return reconstruct_legs(scans, at, settings(raw.get('operation', raw)))

    def test_two_transits_keep_separate_legs_and_restart_sequence(self):
        book = self.book(TWO_LEGS)
        self.assertEqual([leg.number for leg in book.legs], [1, 2])
        self.assertTrue(all(leg.complete for leg in book.legs))
        self.assertEqual([s.ordinal for s in book.legs[0].chain], [1, 2, 3])
        # 新一程的序号重新计数，不再与第一程的同序号记录冲突。
        self.assertEqual([s.ordinal for s in book.legs[1].chain], [1, 2, 3])
        self.assertEqual(book.latest.depot, 'dock-b')
        self.assertEqual(book.latest.departure, 21000)
        self.assertEqual(book.latest.finished, 22000)

    def test_shuffled_payload_is_reordered_by_event_time(self):
        shuffled = [INSPECT_B, DISPATCH_B, ARRIVE_B, INSPECT_A, DISPATCH_A, ARRIVE_A]
        book = self.book(shuffled)
        self.assertEqual(len(book.legs), 2)
        self.assertEqual([leg.depot for leg in book.legs], ['dock-a', 'dock-b'])
        self.assertEqual([s.state for s in book.legs[0].chain],
                         ['dispatch', 'arrive', 'inspect'])

    def test_sequence_and_time_inverted_records_still_chain(self):
        inverted = [
            {'sequence': 1, 'timestamp': 11500, 'event': 'inspect', 'depot': 'dock-a'},
            {'sequence': 2, 'timestamp': 11400, 'event': 'arrive', 'depot': 'dock-a'},
            {'sequence': 3, 'timestamp': 11300, 'event': 'dispatch', 'depot': 'dock-a'},
        ]
        book = self.book(inverted, at=12000)
        self.assertEqual(len(book.legs), 1)
        self.assertTrue(book.legs[0].complete)
        self.assertEqual([s.state for s in book.legs[0].chain],
                         ['dispatch', 'arrive', 'inspect'])

    def test_duplicate_upload_of_whole_batch_counts_once(self):
        doubled = TWO_LEGS + [dict(scan) for scan in TWO_LEGS]
        book = self.book(doubled)
        self.assertEqual(len(book.legs), 2)
        self.assertEqual([len(leg.assigned) for leg in book.legs], [3, 3])
        self.assertEqual([len(leg.chain) for leg in book.legs], [3, 3])

    def test_near_duplicate_scan_within_grace_counts_once(self):
        scans = [DISPATCH_A, ARRIVE_B, INSPECT_B,
                 {'sequence': 3, 'timestamp': 22120, 'event': 'inspect', 'depot': 'dock-b'}]
        book = self.book(scans)
        leg = book.legs[0]
        self.assertTrue(leg.complete)
        self.assertEqual(leg.duplicates, 1)
        self.assertEqual(len(leg.chain), 3)

    def test_late_record_returns_to_its_own_leg(self):
        # 第二程记录排在前面，第一程的记录作为迟到补传混在负载中。
        late = [DISPATCH_B, ARRIVE_B, INSPECT_B,
                DISPATCH_A, ARRIVE_A, INSPECT_A]
        book = self.book(late)
        self.assertEqual(len(book.legs), 2)
        self.assertTrue(all(leg.complete for leg in book.legs))
        self.assertEqual(book.legs[0].finished, 1200)
        self.assertEqual(book.legs[1].finished, 22000)

    def test_completed_handover_is_not_reopened_by_trailing_scan(self):
        scans = [DISPATCH_A, ARRIVE_A, INSPECT_A,
                 {'sequence': 4, 'timestamp': 1300, 'event': 'damage_report', 'depot': 'dock-a'}]
        book = self.book(scans, at=2000)
        leg = book.legs[0]
        self.assertTrue(leg.complete)
        self.assertEqual(leg.redundant, 1)
        self.assertEqual(len(leg.chain), 3)

    def test_timing_restarts_from_each_departure(self):
        # 第一程耗时接近上限；第二程从自己的离站重新计时且很短，应通过。
        scans = [
            {'sequence': 1, 'timestamp': 0, 'event': 'dispatch', 'depot': 'dock-a'},
            {'sequence': 2, 'timestamp': 10000, 'event': 'arrive', 'depot': 'dock-a'},
            {'sequence': 3, 'timestamp': 20000, 'event': 'inspect', 'depot': 'dock-a'},
            DISPATCH_B, ARRIVE_B, INSPECT_B,
        ]
        accepted, reasons = run_assess(scans, at=AT)
        self.assertEqual(reasons, {})
        self.assertEqual(len(accepted), 1)

    def test_leg_overdue_is_measured_from_its_own_departure(self):
        scans = [dict(scan) for scan in TWO_LEGS]
        scans[4] = {'sequence': 2, 'timestamp': 43000, 'event': 'arrive', 'depot': 'dock-b'}
        scans[5] = {'sequence': 3, 'timestamp': 44000, 'event': 'inspect', 'depot': 'dock-b'}
        accepted, reasons = run_assess(scans, at=45000)
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'TRANSFER_OVERDUE': 1})


class TestLegVerdict(unittest.TestCase):
    def test_supplemented_two_leg_item_is_borrowable_at_latest_depot(self):
        accepted, reasons = run_assess(TWO_LEGS)
        self.assertEqual(reasons, {})
        self.assertEqual(len(accepted), 1)
        check = operator_witness(accepted)
        self.assertEqual(check['verified_depot'], 'dock-b')
        self.assertEqual(check['leg_count'], 2)
        self.assertEqual(check['active_leg'], 2)
        self.assertEqual([leg['leg'] for leg in check['legs']], [1, 2])

    def test_scrambled_supplement_does_not_drop_item(self):
        scrambled = [INSPECT_A, DISPATCH_A, ARRIVE_A]
        accepted, reasons = run_assess(scrambled, at=12000, depot='dock-a')
        self.assertEqual(reasons, {})
        self.assertEqual(len(accepted), 1)
        self.assertEqual(operator_witness(accepted)['verified_depot'], 'dock-a')

    def test_duplicate_upload_does_not_contradict_sequence(self):
        accepted, reasons = run_assess(TWO_LEGS + [dict(s) for s in TWO_LEGS])
        self.assertEqual(reasons, {})
        self.assertEqual(len(accepted), 1)

    def test_depot_facet_uses_latest_leg_arrival_depot(self):
        accepted, reasons = run_assess(TWO_LEGS, depot='dock-a')
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'PICKUP_DEPOT_MISMATCH': 1})

    def test_fresh_seal_reinspection_after_leg_departure_passes(self):
        containers = [{'seal': f'S{i}', 'depot': 'dock-b',
                       'inspected_at': 22500 + i, 'condition': 'intact'}
                      for i in range(3)]
        accepted, reasons = run_assess(TWO_LEGS, attributes={
            'containers': containers, 'expected_bins': 3})
        self.assertEqual(reasons, {})
        packing = operator_witness(accepted)['packing']
        self.assertEqual(packing['loaded_bins'], 3)
        self.assertEqual(packing['inspected_bins'], 3)
        self.assertEqual(packing['pending'], 0)

    def test_old_seal_reinspection_before_leg_departure_cannot_count(self):
        containers = [{'seal': f'S{i}', 'depot': 'dock-b',
                       'inspected_at': 20000 + i, 'condition': 'intact'}
                      for i in range(3)]  # 早于第二程离站 21000
        accepted, reasons = run_assess(TWO_LEGS, attributes={
            'containers': containers, 'expected_bins': 3})
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'CONTAINER_INSPECTION_INCOMPLETE': 1})

    def test_seal_at_other_depot_does_not_count(self):
        containers = [{'seal': f'S{i}', 'depot': 'dock-c',
                       'inspected_at': 22500 + i, 'condition': 'intact'}
                      for i in range(3)]
        accepted, reasons = run_assess(TWO_LEGS, attributes={
            'containers': containers, 'expected_bins': 3})
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'CONTAINER_INSPECTION_INCOMPLETE': 1})

    def test_bin_shortage_blocks_borrowable_result(self):
        containers = [{'seal': f'S{i}', 'depot': 'dock-b',
                       'inspected_at': 22500 + i, 'condition': 'intact'}
                      for i in range(2)]
        accepted, reasons = run_assess(TWO_LEGS, attributes={
            'containers': containers, 'expected_bins': 3})
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'CONTAINER_INSPECTION_INCOMPLETE': 1})

    def test_faulty_seal_blocks_borrowable_result(self):
        containers = [
            {'seal': 'S1', 'depot': 'dock-b', 'inspected_at': 22500, 'condition': 'intact'},
            {'seal': 'S2', 'depot': 'dock-b', 'inspected_at': 22510, 'condition': 'intact'},
            {'seal': 'S3', 'depot': 'dock-b', 'inspected_at': 22520, 'condition': 'damaged'},
        ]
        accepted, reasons = run_assess(TWO_LEGS, attributes={
            'containers': containers, 'expected_bins': 3})
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'CONTAINER_INSPECTION_INCOMPLETE': 1})

    def test_future_scans_are_ignored(self):
        accepted, reasons = run_assess([DISPATCH_B], at=1000, depot='dock-a')
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'AWAITING_FIRST_SCAN': 1})

    def test_empty_scan_log_awaits_first_scan(self):
        accepted, reasons = run_assess([])
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'AWAITING_FIRST_SCAN': 1})

    def test_missing_scan_log_is_neutral(self):
        row = {'key': 'plain', 'revision': 1, 'attributes': {}, 'facets': {}}
        candidate = Candidate('plain', row, 1.0)
        query = Request.parse({'query': '折叠月台', 'at': AT, 'request_id': 'neutral'})
        accepted, reasons = assess(SimpleNamespace(policy={}), query, [candidate], Cohort())
        self.assertEqual(reasons, {})
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0].evidence[0]['transfer'], 'no_pending_movement')

    def test_malformed_scan_field_is_invalid_operation_fields(self):
        bad = [{'sequence': 'not-a-number', 'timestamp': 1000,
                'event': 'dispatch', 'depot': 'dock-a'}]
        accepted, reasons = run_assess(bad, at=2000, depot='dock-a')
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {'INVALID_OPERATION_FIELDS': 1})

    def test_operation_policy_settings_still_validate(self):
        self.assertIsNotNone(validate({}))
        policy = {'operation': {'max_transport': 3600, 'repeat_window': 120,
                                'move_states': ['depart', 'arrive', 'recheck']}}
        rule = validate(policy)
        self.assertEqual(rule.latest_delivery, 3600)
        self.assertEqual(rule.duplicate_grace, 120)
        self.assertEqual(rule.move_states, ('depart', 'arrive', 'recheck'))


if __name__ == '__main__':
    unittest.main()
