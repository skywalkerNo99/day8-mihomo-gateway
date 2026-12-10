import copy
import unittest

from day8_gateway.tun_verify import connection_matches


class ConnectionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.row = {'id': 'fresh', 'metadata': {'host': '', 'sniffHost': 'CHATGPT.COM',
                    'inboundName': 'system-tun'}, 'chains': ['Residual-egress']}

    def test_preserved_ip_uses_sniffed_domain(self):
        self.assertTrue(connection_matches(self.row, 'chatgpt.com', 'Residual-egress', set()))
        self.row['metadata'].update(host='chatgpt.com', sniffHost='')
        self.assertTrue(connection_matches(self.row, 'chatgpt.com', 'Residual-egress', set()))

    def test_wrong_domain_chain_inbound_and_old_connections_are_not_evidence(self):
        for field, value in [('sniffHost', 'other.example'), ('inboundName', 'mixed')]:
            row = copy.deepcopy(self.row)
            row['metadata'][field] = value
            self.assertFalse(connection_matches(row, 'chatgpt.com', 'Residual-egress', set()))
        self.assertFalse(connection_matches(self.row, 'chatgpt.com', 'Day8-native', set()))
        self.assertFalse(connection_matches(self.row, 'chatgpt.com', 'Residual-egress', {'fresh'}))
