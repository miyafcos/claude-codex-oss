from __future__ import annotations

import csv
import importlib.util
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        raise HTTPError(request.full_url, code, "リダイレクトは許可しません。", headers, file_pointer)


def _plugin_module(name: str):
    path = Path(__file__).resolve().parents[1] / "runtime" / "ccproxy-plugins" / "opencode_go" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"opencode_go_key_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("OpenCode Go のプラグインを読み込めません。")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_subscription(api_key: str) -> None:
    protocol = _plugin_module("protocol")
    request = Request(
        protocol.USAGE_URL,
        headers={"Authorization": f"Bearer {api_key}", "User-Agent": protocol.USER_AGENT},
        method="GET",
    )
    with build_opener(_NoRedirect()).open(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError("OpenCode Go の利用資格を確認できませんでした。キーは保存していません。")


def _restrict_acl(path: Path, account_sid: str) -> None:
    subprocess.run(
        ["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{account_sid}:F"],
        check=True, capture_output=True,
    )


def _dated_path(target: Path, label: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return target.with_name(f"{target.name}.{label}-{stamp}")


def _save_key(api_key: str) -> Path:
    target = Path.home() / ".claude-codex" / "keys" / "opencode-go.dpapi"
    credentials = _plugin_module("credentials")
    protected = credentials.protect_key(api_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    identity = subprocess.run(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    account_sid = next(csv.reader([identity.stdout.strip()]))[1]
    if not re.fullmatch(r"S-1-[0-9-]+", account_sid):
        raise ValueError("Windowsユーザーの識別子を確認できません。")
    staging = target.with_name(target.name + ".pending-" + uuid4().hex)
    created = False
    try:
        with staging.open("xb") as destination:
            created = True
            destination.write(protected)
        _restrict_acl(staging, account_sid)
        if credentials.read_key(staging) != api_key:
            raise ValueError("保存前の復号検証に失敗しました。旧キーは変更しません。")
        if target.exists():
            backup = _dated_path(target, "bak")
            with backup.open("xb") as destination:
                destination.write(target.read_bytes())
            _restrict_acl(backup, account_sid)
        os.replace(staging, target)
    except BaseException:
        if created and staging.exists():
            staging.rename(_dated_path(target, "quarantine"))
        raise
    return target


def _register_key(api_key: str) -> Path:
    _check_subscription(api_key)
    return _save_key(api_key)


def main() -> None:
    if os.name != "nt":
        raise SystemExit("Windows専用です。")
    import tkinter as tk
    from tkinter import messagebox

    window = tk.Tk()
    window.title("OpenCode Go API キー登録")
    window.geometry("610x280")
    window.resizable(False, False)
    tk.Label(
        window, text="OpenCode Console で発行したキーを入力してください。\nGo の Extra Usage と Console 残高の自動チャージを OFF にしてください。\nWindows の現在のユーザー用にキーを暗号化します。",
        justify="left", padx=20, pady=20,
    ).pack(anchor="w")
    entry = tk.Entry(window, show="*", width=72)
    entry.pack(padx=20, pady=5)
    status = tk.StringVar(value="キーをチャットへ貼り付ける必要はありません。")
    tk.Label(window, textvariable=status, wraplength=560, justify="left").pack(padx=20, pady=10)

    def save() -> None:
        api_key = entry.get().strip()
        if not api_key or any(character.isspace() for character in api_key):
            messagebox.showerror("入力確認", "有効なAPIキーを入力してください。", parent=window)
            return
        status.set("OpenCode Go の利用資格を確認しています…")
        window.update_idletasks()
        try:
            target = _register_key(api_key)
        except (HTTPError, URLError, TimeoutError):
            status.set("APIキーまたは接続を確認できませんでした。保存していません。")
            return
        except ValueError as error:
            status.set(str(error))
            return
        except (OSError, subprocess.SubprocessError, StopIteration):
            status.set("暗号化保存に失敗しました。保存先とアクセス権を確認してください。")
            return
        entry.delete(0, tk.END)
        messagebox.showinfo("登録完了", f"OpenCode Go キーを暗号化保存しました。\n{target}", parent=window)
        window.destroy()

    tk.Button(window, text="Go の利用資格を確認して暗号化保存", command=save, padx=10).pack(pady=5)
    entry.focus_set()
    window.mainloop()


if __name__ == "__main__":
    main()
