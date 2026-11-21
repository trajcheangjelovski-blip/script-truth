"""Local review drafts for accounts without platform automation authorization."""
from pathlib import Path
import hashlib
import sqlite3
import time

DB_PATH = Path(__file__).with_name('social_review.db')

class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try: return super().__exit__(*args)
        finally: self.close()

def db():
    con = sqlite3.connect(DB_PATH, timeout=30, factory=ClosingConnection)
    con.row_factory = sqlite3.Row
    con.execute('CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, account TEXT, target TEXT, body TEXT, status TEXT, external_url TEXT, created_at REAL)')
    return con


def save(account: str, target: str, body: str) -> str:
    key = hashlib.sha256((account + '\n' + target + '\n' + body).encode()).hexdigest()
    with db() as con:
        con.execute('INSERT OR IGNORE INTO drafts VALUES(?,?,?,?,?,?,?)', (key, account, target, body, 'pending_review', None, time.time()))
    return key


def show_window(parent):
    import tkinter as tk
    from tkinter import ttk, messagebox, simpledialog
    from urllib.parse import urlparse
    win = tk.Toplevel(parent)
    win.title('Social drafts — review and publish manually')
    win.geometry('850x600')
    ttk.Label(win, text='Select a draft, review it, then copy and publish manually in Truth Social.').pack(pady=10)
    tree = ttk.Treeview(win, columns=('account','status'), show='headings', height=7)
    for c in ('account','status'): tree.heading(c,text=c.title())
    tree.pack(fill='x',padx=12)
    body = tk.Text(win, wrap='word', height=15)
    body.pack(fill='both',expand=True,padx=12,pady=12)
    with db() as con:
        rows = {r['id']:dict(r) for r in con.execute('SELECT * FROM drafts ORDER BY created_at DESC LIMIT 200')}
    for key,row in rows.items(): tree.insert('', 'end', iid=key, values=(row['account'],row['status']))
    def selected(): return rows.get(tree.selection()[0]) if tree.selection() else None
    def display(_event=None):
        row=selected()
        body.delete('1.0','end')
        if row: body.insert('1.0', row['body'])
    tree.bind('<<TreeviewSelect>>',display)
    def copy():
        if selected():
            win.clipboard_clear(); win.clipboard_append(body.get('1.0','end').strip())
    def complete():
        row=selected()
        if not row: return
        url=simpledialog.askstring('Record manual publication','Paste the actual Truth Social post URL:',parent=win)
        u=urlparse(url or '')
        if u.scheme!='https' or u.hostname!='truthsocial.com' or not u.path.startswith('/@'):
            messagebox.showerror('Invalid URL','Use the actual published Truth Social post URL.',parent=win); return
        with db() as con: con.execute("UPDATE drafts SET status='published',external_url=? WHERE id=?",(url,row['id']))
        row['status']='published'; tree.item(row['id'],values=(row['account'],'published'))
    ttk.Button(win,text='Copy reviewed text',command=copy).pack(side='left',padx=12,pady=12)
    ttk.Button(win,text='Record manual publication',command=complete).pack(side='left',padx=12,pady=12)


def manual_comment_window(parent, cfg):
    import tkinter as tk
    from tkinter import ttk, messagebox
    import threading
    import ai_commenter
    win=tk.Toplevel(parent); win.title('Draft a reply from supplied content'); win.geometry('720x520')
    ttk.Label(win,text='Paste the actual post text. This workflow does not fetch or post to Truth Social.').pack(pady=10)
    account=tk.StringVar(value=next((x.get('name','') for x in cfg.get('accounts',[])),''))
    ttk.Combobox(win,textvariable=account,values=[x.get('name','') for x in cfg.get('accounts',[])],state='readonly').pack()
    content=tk.Text(win,height=14,wrap='word'); content.pack(fill='both',expand=True,padx=12,pady=12)
    status=tk.StringVar(); ttk.Label(win,textvariable=status).pack()
    def generate():
        text=content.get('1.0','end').strip(); name=account.get()
        if not text or not name: return
        button.config(state='disabled'); status.set('Drafting with the configured AI provider…')
        def work():
            try:
                recent=[x.get('comment','') for x in ai_commenter.load_history() if x.get('account')==name]
                with db() as con:
                    recent += [r['body'] for r in con.execute('SELECT body FROM drafts WHERE account=? ORDER BY created_at DESC LIMIT 12',(name,))]
                account_cfg=next((x for x in cfg.get('accounts',[]) if x.get('name')==name),{})
                tone=account_cfg.get('comment_style') or account_cfg.get('tone') or 'natural and thoughtful'
                result=ai_commenter.generate_comment(cfg.get('ai') or {},text,'supplied post',tone,280,recent)
                if not result: raise ValueError('No suitable nonduplicate reply was generated')
                save(name,'manually supplied post',result)
                win.after(0,lambda: (status.set('Saved for review'),button.config(state='normal'),show_window(win)))
            except Exception as exc:
                message=str(exc)
                win.after(0,lambda message=message: (status.set(message),button.config(state='normal')))
        threading.Thread(target=work,daemon=True).start()
    button=ttk.Button(win,text='Generate review draft',command=generate);button.pack(pady=12)
