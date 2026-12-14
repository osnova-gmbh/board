"""Queued edits keep keyboard focus and the selected range when a live screen changes."""
import unittest

from test_index_ui import NODE, func, run


class QueuedEditorFocus(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is not installed")
    def test_replacement_preserves_edit_without_stealing_focus(self):
        got = run("""
const document={activeElement:null}, elsewhere={}; let kept=0;
const scrKeepPlace=()=>{kept++};
function editor(id){ return {dataset:{id},value:'server words',selectionStart:0,selectionEnd:0,
  selectionDirection:'none',scrollTop:0,focusOptions:null,
  focus(options){document.activeElement=this;this.focusOptions=options},
  setSelectionRange(start,end,direction){this.selectionStart=start;this.selectionEnd=end;this.selectionDirection=direction}}; }
function card(old,next){ return {current:old,querySelector(){return this.current},
  set innerHTML(html){ if(document.activeElement===this.current) document.activeElement=null;this.current=next; }}; }
""" + func("scrSetHtml") + """
const old=editor('queued'), next=editor('queued'), c=card(old,next);
old.value='unsaved local words';old.selectionStart=2;old.selectionEnd=12;old.selectionDirection='backward';old.scrollTop=48;
document.activeElement=old;scrSetHtml(c,'changed');
const selected={focused:document.activeElement===next,text:next.value,start:next.selectionStart,
  end:next.selectionEnd,direction:next.selectionDirection,top:next.scrollTop,options:next.focusOptions};
const moved=editor('queued');document.activeElement=elsewhere;scrSetHtml(card(next,moved),'another update');
const notStolen=document.activeElement===elsewhere&&moved.selectionStart===2&&moved.selectionEnd===12;
const other=editor('different');document.activeElement=moved;scrSetHtml(card(moved,other),'different editor');
const notTransferred=document.activeElement!==other&&other.value==='server words';
document.activeElement=other;scrSetHtml(card(other,null),'editor removed');
console.log(JSON.stringify({selected,notStolen,notTransferred,removed:document.activeElement!==other,kept}));
""")
        self.assertEqual(got["selected"], {"focused": True, "text": "unsaved local words", "start": 2,
                                          "end": 12, "direction": "backward", "top": 48,
                                          "options": {"preventScroll": True}})
        self.assertTrue(got["notStolen"] and got["notTransferred"] and got["removed"])
        self.assertEqual(got["kept"], 4)

    def test_screen_redraw_uses_the_edit_preserving_replacement(self):
        self.assertIn("scrSetHtml(c,w.html)", func("scrRender"))


if __name__ == "__main__":
    unittest.main()
