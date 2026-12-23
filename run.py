"""Local launcher: one worker, no auto reload, visible password location."""
import argparse
import os
import threading
import webbrowser
from pathlib import Path

import uvicorn


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--port',type=int,default=8010)
    parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    root=Path(__file__).resolve().parent
    os.chdir(root)
    from app.main import app
    print(f'Local sign-in password: {app.state.store.root / "admin-password.txt"}')
    print('Open this file locally to sign in. Keep the data folder private.')
    print('Before stopping the server, exit each session and verify Dhan positions are flat.')
    if not args.no_browser:
        threading.Timer(2,lambda:webbrowser.open(f'http://127.0.0.1:{args.port}')).start()
    uvicorn.run(app,host='127.0.0.1',port=args.port,workers=1,log_level='warning',access_log=False)
