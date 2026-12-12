import getpass
from auth.local_store import write_secret
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from auth.token_manager import TokenManager


def prompt_and_save_token(path: Path, graphical: bool = False, account: str | None = None) -> None:
    if graphical:
        import tkinter as tk
        from tkinter import simpledialog

        window = tk.Tk()
        window.withdraw()
        window.attributes("-topmost", True)
        try:
            value = simpledialog.askstring(
                "SchoolAPI 登录",
                (f"账号：{account}\n请输入密码，然后点确定。" if account else "请输入学校账号@密码，然后点确定。")
                + "\n输入会隐藏，并保存在本机供下次复用。",
                show="*", parent=window,
            )
        finally:
            window.destroy()
        if value is None:
            raise EOFError("Login cancelled")
        value = account + "@" + value if account else value.strip()
    else:
        if account:
            value = account + "@" + getpass.getpass(f"Password for {account}: ")
        else:
            print("Enter your school account@password. Input is hidden.")
            value = getpass.getpass("Account@password: ").strip()
    if value.startswith("https://genai.shanghaitech.edu.cn/"):
        value = parse_qs(urlsplit(value).query).get("token", [""])[0]
    if value.startswith("Bearer "):
        value = value[7:].strip()
    manager = TokenManager(value)
    if manager.mode == "static":
        manager.get_token()
    write_secret(path, value + "\n")
    print("Login saved locally. A running file-based proxy reloads it automatically.")
