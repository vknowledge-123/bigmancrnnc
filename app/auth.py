import hashlib
import hmac
import secrets
import time
from pathlib import Path


class Auth:
    def __init__(self,store):
        self.store=store
        self.attempts=[]
        if not store.get('private','admin'):
            password=secrets.token_urlsafe(18)
            salt=secrets.token_hex(16)
            store.put('private','admin',dict(salt=salt,hash=self.digest(password,salt)))
            (store.root/'admin-password.txt').write_text(password,encoding='utf-8')

    @staticmethod
    def digest(password,salt):
        return hashlib.pbkdf2_hmac('sha256',password.encode(),salt.encode(),600000).hex()

    def login(self,password):
        now=time.time()
        self.attempts=[t for t in self.attempts if now-t<60]
        if len(self.attempts)>=8:
            raise ValueError('Too many attempts; wait one minute')
        self.attempts.append(now)
        stored=self.store.get('private','admin')
        if not hmac.compare_digest(self.digest(password,stored['salt']),stored['hash']):
            raise ValueError('Incorrect password')
        token=secrets.token_urlsafe(32)
        key=hashlib.sha256(token.encode()).hexdigest()
        self.store.put('auth',key,dict(expires=now+12*3600))
        return token

    def valid(self,token):
        if not token: return False
        row=self.store.get('auth',hashlib.sha256(token.encode()).hexdigest())
        return bool(row and row['expires']>time.time())

    def logout(self,token):
        if token:
            self.store.put('auth',hashlib.sha256(token.encode()).hexdigest(),dict(expires=0))
