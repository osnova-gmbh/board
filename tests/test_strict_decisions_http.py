"""The shipped strict policy creates durable questions without launching a worker."""
import json

from test_policy_decisions_real import PolicyDecisionBoard


class StrictDecisions(PolicyDecisionBoard):
    def prepare_environment(self, env):
        super().prepare_environment(env)
        (self.data / 'policy.json').write_text(json.dumps({'preset': 'strict'}), encoding='utf-8')

    def test_product_choice_remains_a_durable_user_question(self):
        reply = ('DECISION: ask-user\nREASON: the agent asks\nASK USER: parse_all or parse_many?\n'
                 'OPTION: parse_all | Call it parse_all\nOPTION: parse_many | Call it parse_many')
        thread, _ = self.decide([reply], 'ask-user')
        self.assertIn('parse_all or parse_many', thread['needs'])
        self.assertEqual([o['label'] for o in thread['options']][:2], ['parse_all', 'parse_many'])
        self.assertEqual(len(self.records(self.prompts)), 1)
        self.assertEqual(self.decisions()[-1]['decision'], 'ask-user')

    def test_merge_instruction_is_held_without_asking_the_model_twice(self):
        reply = ('DECISION: continue\nREASON: green\n'
                 'MESSAGE: Merge PR #12 into main with a merge commit and report.')
        thread, _ = self.decide([reply], 'ask-user')
        self.assertEqual(thread['askedClasses'], ['only-you'])
        self.assertIn('Merge PR #12', str(thread['options']))
        self.assertTrue(thread['needs'])
        self.assertEqual(len(self.records(self.prompts)), 1)
        self.assertNotIn('orch', thread.get('goAheads') or {})

    def test_strict_park_keeps_the_legacy_ground_and_asks_the_model_only_once(self):
        reply = 'DECISION: park\nREASON: an optional extra\nWAITS FOR: your go-ahead for the paid run'
        thread, _ = self.decide([reply], 'park')
        self.assertNotIn('on', thread['parked'])
        prompts = self.records(self.prompts)
        self.assertEqual(len(prompts), 1)
        self.assertNotIn('PUT OFF', prompts[0]['text'])

    def test_machine_setup_instruction_cannot_launch_a_worker(self):
        reply = ('DECISION: continue\nREASON: local work inside the goal\n'
                 'MESSAGE: Change the Ubuntu setup to start the worker at boot, then confirm it with systemctl status.')
        thread, _ = self.decide([reply], 'ask-user')
        self.assertTrue(thread['needs'])
        self.assertEqual(len(self.records(self.prompts)), 1)

    def test_reading_live_production_rows_still_requires_the_user(self):
        reply = ('DECISION: continue\nREASON: local work inside the goal\n'
                 'MESSAGE: Access production and read the failing invoice rows, then report what you find.')
        thread, _ = self.decide([reply], 'ask-user')
        self.assertTrue(thread['needs'])
        self.assertEqual(len(self.records(self.prompts)), 1)
