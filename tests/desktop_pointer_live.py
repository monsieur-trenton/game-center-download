"""Explicit pointer/return integration check on prepared, authenticated X :95."""
import ctypes as C
import json
import os
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from game_room.home import Home,Gtk,GLib
from game_room.adapters import State
from game_room.lifecycle import windows
ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'reports/private/station-improvements'
assert os.environ['DISPLAY']==':95','This test never sends input to TV or RDP.'
(BASE/'pointer-state.json').write_text('{}');(BASE/'pointer-released').unlink(missing_ok=True)
log=(BASE/'receiver.log').open('w')
receiver=subprocess.Popen(['/usr/bin/python3',str(ROOT/'tests/fixtures/controller/input_receiver.py'),str(BASE/'pointer-events.json')],stdout=log,stderr=log)
class Worker:
    enabled=True;generation=0
    def enable(self,value):self.enabled=value
    def stop(self):pass
app=Home(keyboard_only=True);app.worker=Worker();app.menu()
source_launch=app.launch

def launch(argv,**kwargs):
    assert argv==['/usr/bin/python3','-m','game_room.desktop_pointer']
    source_launch(['/usr/bin/python3',str(ROOT/'tests/fixtures/controller/desktop_pad.py'),str(BASE)],**kwargs)
app.launch=launch
state={'phase':0,'started':time.monotonic(),'checks':[]}

def set_pad(**data):
    pending=BASE/'pointer-pending';pending.write_text(json.dumps(data));pending.replace(BASE/'pointer-state.json')

def events():return json.loads((BASE/'pointer-events.json').read_text())

def tick():
    try:
        assert time.monotonic()-state['started']<25,'Desktop pointer integration timed out'
        phase=state['phase']
        if phase==0:
            subprocess.run(['wmctrl','-r','Game Room controller test receiver','-e','0,850,250,900,700'],check=True)
            next(b for b in app.buttons if b.get_label()=='Use desktop with gamepad mouse').clicked()
            state['checks'].append('Real menu starts pointer mode and suspends launcher input')
            assert app.adapter.state==State.ACTIVE and not app.worker.enabled
        elif phase==1:
            if not any(w['title'].startswith('Gamepad mouse') for w in windows(os.environ)):return True
            x=C.CDLL('libX11.so.6');t=C.CDLL('libXtst.so.6');x.XOpenDisplay.argtypes=[C.c_char_p];x.XOpenDisplay.restype=C.c_void_p
            x.XFlush.argtypes=x.XCloseDisplay.argtypes=[C.c_void_p];t.XTestFakeMotionEvent.argtypes=[C.c_void_p,C.c_int,C.c_int,C.c_int,C.c_ulong]
            d=x.XOpenDisplay(b':95');assert d;t.XTestFakeMotionEvent(d,-1,1150,450,0);x.XFlush(d);x.XCloseDisplay(d)
            set_pad(x=.8,select=1)
        elif phase==2:
            assert ['button',1,True] in events()['events'],events()
            set_pad(back=1,hat=-1)
        elif phase==3:
            data=events();assert ['button',1,False] in data['events'] and ['button',3,True] in data['events'],data
            assert any(e[0]=='motion' for e in data['events']) and any(e[0]=='scroll' for e in data['events']),data
            state['checks'].append('Pointer motion, left drag/release, right click and wheel reached the actual X11 receiver')
            set_pad(menu=1)  # Exit with a mouse button still held; cleanup must release it.
        elif phase==4:
            if app.adapter.state!=State.IDLE:return True
            assert app.view=='menu' and app.worker.enabled
            assert (BASE/'pointer-released').read_text()=='yes'
            assert not events()['buttons'],events()
            state['checks'].append('Start releases the drag/controller lease and returns to an active controller menu')
            (BASE/'pointer-live.json').write_text(json.dumps({'passed':True,'checks':state['checks'],'physical_gamepad_simulated':False,'test_input':'process-local pad state; X11 :95 only'},indent=2))
            app.destroy();return False
        state['phase']+=1
    except Exception as error:
        (BASE/'pointer-live.json').write_text(json.dumps({'passed':False,'checks':state['checks'],'error':str(error)},indent=2))
        app.destroy();return False
    return True
GLib.timeout_add(500,tick)
try:Gtk.main()
finally:
    set_pad()
    if app.adapter.process and app.adapter.process.poll() is None:
        app.adapter.process.terminate();app.adapter.process.wait(timeout=5)
    receiver.terminate();receiver.wait(timeout=5);log.close()
assert json.loads((BASE/'pointer-live.json').read_text())['passed']
