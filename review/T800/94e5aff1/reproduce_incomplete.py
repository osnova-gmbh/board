"""Independent actual temporary file/SQLite intake reproduction; no implementation edits."""
import json
import pathlib
import sys
import unittest
ROOT=pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'tests'))
from readable_tool_fixture import ReadableToolFixture
class Incomplete(ReadableToolFixture):
    def test_direct_and_file_intake_drop_explicit_incomplete_flag(self):
        from board import config
        for number,mode in enumerate(('direct','file'),1):
            with self.subTest(mode=mode):
                self.store.state['permissions']=[]
                req={'id':f'{number:012x}','thread':'TEST','run':'synthetic','tool':'synthetic_tool','input':{'message':'TRUNCATED_SCOPE_ONLY'},'inputIncomplete':True,'proof_sha256':'0'*64}
                before=self.permissions.request_limit_error(req)
                self.assertIn('unavailable',before)
                if mode=='direct':
                    result=self.permissions.take_request(req)
                else:
                    self.permissions.FILE_BRIDGE_RUNS.add('synthetic')
                    self.addCleanup(self.permissions.FILE_BRIDGE_RUNS.discard,'synthetic')
                    req.pop('proof_sha256')
                    pending=config.PENDING/(req['id']+'.json')
                    pending.write_text(json.dumps(req))
                    result=self.permissions.take(pending)
                cards=list(self.store.state['permissions'])
                self.assertEqual(len(cards),1,'reproduction requires persisted approvable incomplete context')
                self.assertEqual(cards[0]['state'],'waiting')
                self.assertNotIn('inputIncomplete',cards[0])
                self.store.save_and_push()
                saved=self.store.board_store().read_state()['permissions']
                self.assertEqual(saved[0]['state'],'waiting')
                self.assertNotIn('inputIncomplete',saved[0])
                print(json.dumps({'mode':mode,'raw_limit_error':before,'intake_result':result,'card_state':saved[0]['state'],'flag_retained':'inputIncomplete' in saved[0],'input':saved[0]['input']}))
if __name__=='__main__':unittest.main(verbosity=2)
