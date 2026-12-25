"""Synchronous native restore replies must not require an invented task ID."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from test_xunlei_source_completeness import page, source_client
from test_transfer_token_rotation import SOURCE, OWNED


class XunleiSynchronousRestoreTests(unittest.TestCase):
    def run_restore(self, reply):
        client, _ = source_client([page(['one', 'two'])])
        self.addCleanup(client.session.close)
        original = client._request_pan.side_effect
        def request(method, url, **kwargs):
            if url.endswith('/share/restore'):
                return deepcopy(reply)
            return original(method, url, **kwargs)
        client._request_pan.side_effect = request
        client.begin_transfer_trace()
        recorder = Mock()
        with client._transfer_file_receipts(recorder):
            result = client.store(SOURCE)
        return client, recorder, result

    @staticmethod
    def completed(**changes):
        return {'restore_status': 'RESTORE_COMPLETE',
                'params': {'trace_file_ids': {'one': 'saved-one', 'two': 'saved-two'}}, **changes}

    def assert_no_share(self, client):
        self.assertFalse(any(c.args[0] == 'POST' and c.args[1].endswith('/share')
                             for c in client._request_pan.call_args_list))
        client.add_ad.assert_not_called()

    def test_sync_completed_mapping_without_task_id_delivers_once_without_task_poll(self):
        client, recorder, result = self.run_restore(self.completed())
        self.assertEqual(('saved-one,saved-two', 'one.mkv', OWNED), result)
        client._wait_task.assert_not_called()
        self.assertEqual(1, sum(c.args[1].endswith('/share/restore') for c in client._request_pan.call_args_list))
        self.assertEqual(['saved-one', 'saved-two'], recorder.call_args_list[-1].args[1])

    def test_sync_mapping_accepts_json_string_and_preserves_requested_source_order(self):
        reply = self.completed(params={'trace_file_ids': '{"two":"saved-two","one":"saved-one"}'})
        client, _, result = self.run_restore(reply)
        self.assertEqual('saved-one,saved-two', result[0])
        client._wait_task.assert_not_called()

    def test_mapping_for_other_source_cannot_publish_matching_count(self):
        reply = self.completed(params={'trace_file_ids': {'unrelated-one': 'saved-one', 'unrelated-two': 'saved-two'}})
        client, _, result = self.run_restore(reply)
        self.assertEqual((None, None, None), result)
        self.assert_no_share(client)

    def test_incomplete_mapping_is_retained_as_partial_evidence_without_sharing(self):
        reply = self.completed(params={'trace_file_ids': {'one': 'saved-one'}})
        client, recorder, result = self.run_restore(reply)
        self.assertEqual((None, None, None), result)
        self.assertEqual(['saved-one'], recorder.call_args_list[-1].args[1])
        self.assert_no_share(client)

    def test_pending_failed_or_contradictory_sync_reply_cannot_publish_ids(self):
        replies = [self.completed(restore_status='RESTORE_PENDING'),
                   self.completed(restore_status='RESTORE_FAILED'), self.completed(progress=99),
                   self.completed(phase='PHASE_TYPE_ERROR'), self.completed(error_code=9),
                   self.completed(error='provider error')]
        for reply in replies:
            with self.subTest(reply=reply):
                client, _, result = self.run_restore(reply)
                self.assertEqual((None, None, None), result)
                self.assert_no_share(client)

    def test_duplicate_root_and_source_ids_are_not_new_saved_targets(self):
        for mapping in ({'one': 'same', 'two': 'same'}, {'one': '0', 'two': 'saved-two'},
                        {'one': 'one', 'two': 'two'}, {'one': '../private', 'two': 'saved-two'}):
            with self.subTest(mapping=mapping):
                client, _, result = self.run_restore(self.completed(params={'trace_file_ids': mapping}))
                self.assertEqual((None, None, None), result)
                self.assert_no_share(client)

    def test_mapping_without_terminal_status_is_not_implicitly_successful(self):
        reply = self.completed()
        del reply['restore_status']
        client, _, result = self.run_restore(reply)
        self.assertEqual((None, None, None), result)
        self.assert_no_share(client)


if __name__ == '__main__':
    unittest.main()
