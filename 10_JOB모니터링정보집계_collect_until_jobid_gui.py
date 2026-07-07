from __future__ import annotations

import csv
import json
import shutil
import subprocess
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError, Page

try:
    # 실제 운영에서 쓰는 컬럼 매핑 모듈(있으면 이걸 사용)
    from update_jobs_from_saved_html import HEADERS_TARGET, map_row
except Exception:
    # 폴백: companion 모듈이 없어도 단독 실행되도록 최소 스키마/매핑 제공.
    # 정확한 컬럼 매핑은 원본 update_jobs_from_saved_html.map_row을 따른다.
    HEADERS_TARGET = [
        "Job ID", "사용자", "사용자 ID", "Project ID", "Job Title", "AI Type",
        "출발어", "도착어", "길이", "길이(1)", "길이(2)", "길이(초)",
        "등록일", "등록일(변환)", "자막 파일 여부", "상태", "점수",
        "링크", "언어 개수", "비고", "이슈",
    ]

    def map_row(cells, links):
        rec = {h: "" for h in HEADERS_TARGET}
        if not cells:
            return rec
        # 표의 셀을 앞에서부터 대상 헤더에 순서대로 채운다(원본 매핑의 근사치).
        for h, val in zip(HEADERS_TARGET, cells):
            rec[h] = val
        flat_links = [u for group in (links or []) for u in group]
        if flat_links:
            rec["링크"] = flat_links[0]
        return rec

APP_DIR = Path.home() / "AppData" / "Local" / "ai_job_csv_collector"
APP_DIR.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = APP_DIR / "ai_job_csv_collector_settings.json"


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def extract_first_job_id(page: Page) -> str:
    loc = page.locator("table tbody tr td:first-child")
    if loc.count() == 0:
        return ""
    txt = normalize_space(loc.first.inner_text())
    m = re.search(r"(\d+)", txt)
    return m.group(1) if m else txt


def click_pagination(page: Page, label: str, timeout_ms: int = 15000) -> bool:
    btn = page.locator("ul.pagination button.page-link", has_text=label).first
    if btn.count() == 0:
        return False
    try:
        parent_li = btn.locator("xpath=ancestor::li[1]")
        li_class = (parent_li.get_attribute("class") or "").lower()
        if "disabled" in li_class:
            return False
    except Exception:
        pass
    if btn.is_disabled():
        return False

    before = extract_first_job_id(page)
    try:
        btn.click(timeout=2000)
    except Exception:
        return False

    start = time.time()
    while time.time() - start < (timeout_ms / 1000):
        time.sleep(0.2)
        after = extract_first_job_id(page)
        if after and after != before:
            return True
    return False


def ensure_table(page: Page, timeout_ms: int = 15000) -> None:
    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    page.locator("table thead th", has_text="Job ID").first.wait_for(timeout=timeout_ms)


def extract_rows(page: Page) -> List[Dict[str, str]]:
    js = r"""
() => {
  const rows = Array.from(document.querySelectorAll('table tbody tr'));
  return rows.map((tr) => {
    const tds = Array.from(tr.querySelectorAll('td'));
    const cells = tds.map(td => (td.innerText || '').replace(/\u00a0/g,' ').replace(/\s+/g,' ').trim());
    const links = tds.map(td => Array.from(td.querySelectorAll('a')).map(a => a.href));
    return { cells, links };
  });
}
"""
    raw = page.evaluate(js)
    result: List[Dict[str, str]] = []
    for row in raw:
        rec = map_row(row.get("cells", []), row.get("links", []))
        if rec and rec.get("Job ID"):
            rec["길이(초)"] = ""
            result.append(rec)
    return result


def write_csv(records: List[Dict[str, str]], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=HEADERS_TARGET)
        w.writeheader()
        for r in records:
            w.writerow(r)


class JobCollectorGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("AI Job CSV Collector")
        self.root.geometry("900x600")

        self.cdp_var = tk.StringVar(value="http://127.0.0.1:9222")
        self.chrome_path_var = tk.StringVar(value="")
        self.debug_port_var = tk.StringVar(value="9222")
        self.profile_dir_var = tk.StringVar(value=str(APP_DIR / "chrome-cdp-profile"))
        self.start_url_var = tk.StringVar(value="https://admin.jamake.io/aiJob")
        self.stop_job_id_var = tk.StringVar()
        self.output_var = tk.StringVar(value=str(APP_DIR / f"ai_jobs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"))

        self.tabs: List[dict] = []
        self.tab_choice_var = tk.StringVar()
        self.collecting = False

        self.load_settings()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self):
        frm = ttk.Frame(self.root, padding=12)
        frm.pack(fill="both", expand=True)

        row = 0
        ttk.Label(frm, text="Chrome 경로").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.chrome_path_var, width=50).grid(row=row, column=1, sticky="we", padx=6)
        ttk.Button(frm, text="찾기", command=self.choose_chrome).grid(row=row, column=2, padx=6)

        row += 1
        ttk.Label(frm, text="디버그 포트").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.debug_port_var, width=12).grid(row=row, column=1, sticky="w", padx=6)

        row += 1
        ttk.Label(frm, text="프로필 폴더").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.profile_dir_var, width=50).grid(row=row, column=1, sticky="we", padx=6)
        ttk.Button(frm, text="경로 선택", command=self.choose_profile_dir).grid(row=row, column=2, padx=6)

        row += 1
        ttk.Label(frm, text="시작 URL").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.start_url_var, width=50).grid(row=row, column=1, sticky="we", padx=6)
        ttk.Button(frm, text="CDP 크롬 실행", command=self.start_cdp_chrome).grid(row=row, column=2, padx=6)

        row += 1
        ttk.Label(frm, text="CDP Endpoint").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.cdp_var, width=50).grid(row=row, column=1, sticky="we", padx=6)
        ttk.Button(frm, text="탭 목록 불러오기", command=self.load_tabs).grid(row=row, column=2, padx=6)

        row += 1
        ttk.Label(frm, text="대상 탭").grid(row=row, column=0, sticky="nw", pady=(10, 0))
        self.tab_combo = ttk.Combobox(frm, textvariable=self.tab_choice_var, state="readonly", width=100)
        self.tab_combo.grid(row=row, column=1, columnspan=2, sticky="we", padx=6, pady=(10, 0))

        row += 1
        ttk.Label(frm, text="중단 Job ID").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(frm, textvariable=self.stop_job_id_var, width=20).grid(row=row, column=1, sticky="w", padx=6, pady=(10, 0))

        row += 1
        ttk.Label(frm, text="출력 CSV").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(frm, textvariable=self.output_var, width=70).grid(row=row, column=1, sticky="we", padx=6, pady=(10, 0))
        ttk.Button(frm, text="경로 선택", command=self.choose_output).grid(row=row, column=2, padx=6, pady=(10, 0))

        row += 1
        btn_frm = ttk.Frame(frm)
        btn_frm.grid(row=row, column=0, columnspan=3, sticky="w", pady=12)
        self.run_btn = ttk.Button(btn_frm, text="수집 시작", command=self.start_collect)
        self.run_btn.pack(side="left", padx=(0, 8))

        row += 1
        ttk.Label(frm, text="로그").grid(row=row, column=0, sticky="w")
        row += 1
        self.log_text = tk.Text(frm, height=22)
        self.log_text.grid(row=row, column=0, columnspan=3, sticky="nsew")

        frm.columnconfigure(1, weight=1)
        frm.rowconfigure(row, weight=1)

    def log(self, msg: str):
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.root.update_idletasks()

    def load_settings(self):
        if not SETTINGS_FILE.exists():
            return
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            self.cdp_var.set(data.get("cdp_endpoint", self.cdp_var.get()))
            self.chrome_path_var.set(data.get("chrome_path", self.chrome_path_var.get()))
            self.debug_port_var.set(data.get("debug_port", self.debug_port_var.get()))
            self.profile_dir_var.set(data.get("profile_dir", self.profile_dir_var.get()))
            self.start_url_var.set(data.get("start_url", self.start_url_var.get()))
            self.stop_job_id_var.set(data.get("stop_job_id", self.stop_job_id_var.get()))
            self.output_var.set(data.get("output_csv", self.output_var.get()))
        except Exception:
            # 설정 파일이 깨진 경우 무시하고 기본값으로 동작
            pass

    def save_settings(self):
        data = {
            "cdp_endpoint": self.cdp_var.get().strip(),
            "chrome_path": self.chrome_path_var.get().strip(),
            "debug_port": self.debug_port_var.get().strip(),
            "profile_dir": self.profile_dir_var.get().strip(),
            "start_url": self.start_url_var.get().strip(),
            "stop_job_id": self.stop_job_id_var.get().strip(),
            "output_csv": self.output_var.get().strip(),
        }
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            self.log(f"설정 저장 실패(무시): {e}")

    def on_close(self):
        try:
            self.save_settings()
        finally:
            self.root.destroy()

    def choose_output(self):
        current = Path(self.output_var.get().strip()) if self.output_var.get().strip() else None
        if current and current.suffix.lower() == ".csv":
            initial_dir = str(current.parent)
            initial_file = current.name
        else:
            initial_dir = str(APP_DIR)
            initial_file = f"ai_jobs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

        path = filedialog.asksaveasfilename(
            title="CSV 저장 위치 선택",
            defaultextension=".csv",
            initialdir=initial_dir,
            initialfile=initial_file,
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if path:
            if not path.lower().endswith(".csv"):
                path = path + ".csv"
            self.output_var.set(path)
            self.save_settings()

    def choose_chrome(self):
        path = filedialog.askopenfilename(
            title="chrome.exe 선택",
            filetypes=[("Chrome", "chrome.exe"), ("Executable", "*.exe"), ("All files", "*.*")],
        )
        if path:
            self.chrome_path_var.set(path)
            self.save_settings()

    def choose_profile_dir(self):
        path = filedialog.askdirectory(title="CDP용 프로필 폴더 선택")
        if path:
            self.profile_dir_var.set(path)
            self.save_settings()

    def find_chrome_executable(self) -> str:
        manual = self.chrome_path_var.get().strip()
        if manual and Path(manual).exists():
            return manual

        candidates = [
            shutil.which("chrome"),
            shutil.which("chrome.exe"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for c in candidates:
            if c and Path(c).exists():
                return c
        raise RuntimeError("chrome.exe를 찾지 못했습니다. Chrome 경로를 직접 지정해 주세요.")

    def start_cdp_chrome(self):
        try:
            chrome = self.find_chrome_executable()
            if chrome.lower().endswith(".lnk"):
                raise RuntimeError("Chrome 경로는 바로가기(.lnk) 말고 chrome.exe를 지정해 주세요.")
            port = self.debug_port_var.get().strip() or "9222"
            if not port.isdigit():
                raise RuntimeError("디버그 포트는 숫자여야 합니다.")
            profile_dir_input = self.profile_dir_var.get().strip() or str(APP_DIR / "chrome-cdp-profile")
            profile_dir = Path(profile_dir_input)
            if not profile_dir.is_absolute():
                profile_dir = (APP_DIR / profile_dir).resolve()
            profile_dir.mkdir(parents=True, exist_ok=True)
            start_url = self.start_url_var.get().strip() or "about:blank"

            cmd = [
                chrome,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={str(profile_dir)}",
                start_url,
            ]
            try:
                subprocess.Popen(cmd)
            except PermissionError:
                # 일부 환경에서 직접 실행이 차단되면 Start-Process로 폴백
                ps_cmd = [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"Start-Process -FilePath '{chrome}' -ArgumentList '--remote-debugging-port={port}','--user-data-dir={str(profile_dir)}','{start_url}'",
                ]
                subprocess.Popen(ps_cmd)
            except OSError:
                # 마지막 폴백: cmd start
                subprocess.Popen(
                    [
                        "cmd",
                        "/c",
                        "start",
                        "",
                        chrome,
                        f"--remote-debugging-port={port}",
                        f"--user-data-dir={str(profile_dir)}",
                        start_url,
                    ]
                )
            self.cdp_var.set(f"http://127.0.0.1:{port}")
            self.save_settings()
            self.log(f"CDP 크롬 실행: port={port}, profile={profile_dir}")
            self.log("크롬에서 로그인/대상 페이지 준비 후 '탭 목록 불러오기'를 눌러 주세요.")
        except Exception as e:
            messagebox.showerror("실행 실패", str(e))

    def load_tabs(self):
        cdp = self.cdp_var.get().strip()
        if not cdp:
            messagebox.showerror("오류", "CDP Endpoint를 입력해 주세요.")
            return

        try:
            self.save_settings()
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp)
                pages = []
                for ctx in browser.contexts:
                    pages.extend(ctx.pages)

                self.tabs = []
                labels = []
                for i, p in enumerate(pages, start=1):
                    try:
                        title = p.title()
                    except Exception:
                        title = "(title unavailable)"
                    label = f"[{i}] {title} | {p.url}"
                    labels.append(label)
                    self.tabs.append({"index": i - 1, "label": label})

            self.tab_combo["values"] = labels
            if labels:
                self.tab_combo.current(0)
                self.log(f"탭 {len(labels)}개를 불러왔습니다.")
            else:
                self.log("연결된 탭이 없습니다.")
        except Exception as e:
            messagebox.showerror("연결 실패", str(e))

    def start_collect(self):
        if self.collecting:
            return

        stop_job_id = re.sub(r"\D", "", self.stop_job_id_var.get().strip())
        if not stop_job_id:
            messagebox.showerror("입력 오류", "중단 Job ID를 입력해 주세요.")
            return

        if not self.tabs or not self.tab_choice_var.get():
            messagebox.showerror("선택 오류", "먼저 탭 목록을 불러오고 대상 탭을 선택해 주세요.")
            return

        output_path = self.output_var.get().strip()
        if not output_path:
            messagebox.showerror("입력 오류", "출력 CSV 경로를 지정해 주세요.")
            return

        selected_label = self.tab_choice_var.get()
        tab_info = next((t for t in self.tabs if t["label"] == selected_label), None)
        if tab_info is None:
            messagebox.showerror("선택 오류", "대상 탭 정보가 유효하지 않습니다.")
            return

        self.collecting = True
        self.run_btn.configure(state="disabled")
        self.save_settings()

        thread = threading.Thread(
            target=self._collect_worker,
            args=(self.cdp_var.get().strip(), tab_info["index"], stop_job_id, Path(output_path)),
            daemon=True,
        )
        thread.start()

    def _collect_worker(self, cdp: str, tab_index: int, stop_job_id: str, output_path: Path):
        try:
            self.log("수집을 시작합니다...")
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp)
                pages = []
                for ctx in browser.contexts:
                    pages.extend(ctx.pages)
                if tab_index >= len(pages):
                    raise RuntimeError("선택한 탭 인덱스가 유효하지 않습니다. 탭 목록을 다시 불러와 주세요.")

                page = pages[tab_index]
                page.bring_to_front()
                ensure_table(page)
                self.log("대상 탭 확인 완료")

                click_pagination(page, "처음")
                time.sleep(0.3)

                collected: List[Dict[str, str]] = []
                seen_ids = set()
                visited_pages = 0
                found_stop = False

                while True:
                    rows = extract_rows(page)
                    if not rows:
                        break

                    visited_pages += 1
                    self.log(f"페이지 {visited_pages} 처리 중... 행 {len(rows)}개")

                    for rec in rows:
                        jid = rec.get("Job ID", "")
                        if jid == stop_job_id:
                            found_stop = True
                            self.log(f"중단 Job ID 발견: {stop_job_id}")
                            break
                        if jid and jid not in seen_ids:
                            seen_ids.add(jid)
                            collected.append(rec)

                    if found_stop:
                        break

                    moved = click_pagination(page, "다음")
                    if not moved:
                        self.log("마지막 페이지로 판단되어 수집 종료")
                        break
                    time.sleep(0.2)

                collected.sort(key=lambda r: int(r.get("Job ID", "0")) if str(r.get("Job ID", "")).isdigit() else 0)
                write_csv(collected, output_path)
                self.log(f"수집 완료: {len(collected)}건")
                self.log(f"방문 페이지: {visited_pages}")
                self.log(f"CSV 저장: {output_path}")

        except PWTimeoutError as e:
            self.log(f"TIMEOUT: {e}")
            messagebox.showerror("Timeout", str(e))
        except Exception as e:
            self.log(f"ERROR: {e}")
            messagebox.showerror("오류", str(e))
        finally:
            self.collecting = False
            self.run_btn.configure(state="normal")


def main():
    root = tk.Tk()
    app = JobCollectorGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
