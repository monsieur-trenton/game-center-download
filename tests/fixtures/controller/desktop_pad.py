"""Process-local fake pad; the production physical-controller gate stays intact."""
from pathlib import Path
import json,sys
from types import SimpleNamespace
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT))
from game_room import desktop_pointer as pointer
BASE=Path(sys.argv[1])
class Pad:
    def __init__(self,*_):
        self.buttons={'select':1,'back':2,'menu':9};self.state={}
    def lease(self):return True
    def read(self):
        data=json.loads((BASE/'pointer-state.json').read_text());self.data=data
        self.state={(1,1):data.get('select',0),(1,2):data.get('back',0),(1,9):data.get('menu',0),(3,17):data.get('hat',0)}
    def axis(self,code):return self.data.get('x' if code==0 else 'y',0)
    def close(self):(BASE/'pointer-released').write_text('yes')
with patch('game_room.startup.local_session',return_value={'Seat':'fixture'}), \
     patch('game_room.stream_controls.configured_controller',return_value=SimpleNamespace(guid='fixture')), \
     patch.object(pointer,'load_json',return_value={'fixture':{}}),patch.object(pointer,'Pad',Pad):
    pointer.main()
