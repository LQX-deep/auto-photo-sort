"""对真实源码 src/AI.py 做离线验证：不联网、不读真实密钥，百度接口全换成桩。

跑法： python -X utf8 tests/test_ai.py
"""

import json
import io
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)

import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox

from PIL import Image
from requests.exceptions import ConnectionError as NetDown

import AI
from stubs import StubClient, make_image

PASS, FAIL = [], []


class ByteClient(StubClient):
    """和 StubClient 一样不联网，但把真正发出去的字节留下来 ——
    判「有没有压小」只能看发出去的那份，光看长度不够。"""

    def __init__(self, payload):
        super().__init__(payload)
        self.sent = []

    def advancedGeneral(self, image, options=None):
        self.sent.append(image)
        return super().advancedGeneral(image, options)


class SlowClient:
    """按照片的胖瘦决定回多快、回什么：竖着的那张故意慢半拍。
    并发之后「谁先问完」和「谁先提交」不是一回事，专门拿来验落盘顺序。"""

    def __init__(self, slow=0.35):
        self.slow = slow
        self.lock = threading.Lock()
        self.inflight = self.peak = 0

    def advancedGeneral(self, image, options=None):
        with Image.open(io.BytesIO(image)) as img:
            wide, tall = img.size
        with self.lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
        try:
            if tall > wide:
                time.sleep(self.slow)
                keyword, root = "人像", "人物"
            else:
                keyword, root = "天空", "自然风景"
        finally:
            with self.lock:
                self.inflight -= 1
        return {"result": [{"keyword": keyword, "score": 0.9, "root": root}]}


class FlakyClient(StubClient):
    """前 fail_times 次回「问得太快」（错误码 18），之后就正常回。
    这种应当自己退几秒重试，不该把整批带走。"""

    def __init__(self, payload, fail_times):
        super().__init__(payload)
        self.fail_times = fail_times
        self.tries = 0
        self.lock = threading.Lock()

    def advancedGeneral(self, image, options=None):
        with self.lock:
            self.tries += 1
            if self.fail_times > 0:
                self.fail_times -= 1
                return {"error_code": 18, "error_msg": "Open api qps request limit reached"}
        return super().advancedGeneral(image, options)


def big_photo(path, side=2200):
    """真·相机原图量级的文件：纯噪声 JPEG 压不动，稳过 2.9 MB 上限。"""
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(
        path, "JPEG", quality=98, subsampling=0)


def repo_files(app):
    return [os.path.join(root, name)
            for root, _, names in os.walk(app.target_dir) for name in names]


def queued(app):
    events = []
    while True:
        try:
            events.append(app._ui_queue.get_nowait())
        except queue.Empty:
            return events


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")


def real_app(payload, tmp, repo):
    """走真正的 __init__，只是把密钥读取和百度客户端换成桩。"""
    root = tk.Tk()
    root.withdraw()
    AI.AutoMonitorApp.load_keys = lambda self: True
    AI.AutoMonitorApp.app_id = "x"
    AI.AutoMonitorApp.api_key = "y"
    AI.AutoMonitorApp.secret_key = "z"
    app = AI.AutoMonitorApp(root)
    app.init_repo_name = app.repo_name      # __init__ 自己算出来的，后面会被测试覆盖
    app.init_target_dir = app.target_dir    # 同上：仓库路径不能被测试的临时目录顶掉
    app.client = StubClient(payload)
    app.target_dir = os.path.join(tmp, repo)
    app.repo_name = os.path.basename(app.target_dir)
    # 测试里任何一次 save_settings 都不能写进她真 %LOCALAPPDATA%，
    # 否则她下次打开程序，界面里记着的是个已经删掉的临时目录。
    app.settings_path = lambda: os.path.join(tmp, "cfg_test", repo, "settings.json")
    return root, app


def drained(app, root):
    app.drain_ui()
    return app.log_area.get("1.0", tk.END)


def wait_job(app, root, seconds=10):
    """等后台那一轮真的跑完（顺带把队列排空），别用固定 sleep 猜。"""
    end = time.time() + seconds
    while app.job_running and time.time() < end:
        root.update()
        time.sleep(0.02)
    drained(app, root)
    return not app.job_running


def main():
    tmp = tempfile.mkdtemp(prefix="realai_")
    try:
        # 1. 真正的 category_map 是否与源码一致（加了「艺术」后是 15 个大类）
        root, app = real_app({"result": []}, tmp, "r1")
        check("真实 __init__ 构建成功", len(app.category_map) == 15, list(app.category_map))
        check("书画作品有地方放了", "艺术" in app.category_map, list(app.category_map))
        check("队列与主线程泵已挂上", isinstance(app._ui_queue, queue.Queue))
        check("仓库目录名由 __init__ 正确推导", app.init_repo_name == "AI_自动整理仓库", app.init_repo_name)

        # 2. 接口错误码必须抛出来，不再退化成按长宽比猜
        root.destroy()
        root, app = real_app({"error_code": 4, "error_msg": "Access token invalid"}, tmp, "r2")
        p = os.path.join(tmp, "err.png"); make_image(p, size=(800, 600))
        with open(p, "rb") as f:
            try:
                app.classify_image(f.read())
                check("接口错误码显式抛出", False, "没抛异常")
            except RuntimeError as e:
                check("接口错误码显式抛出", "Access token invalid" in str(e), str(e)[:50])
        root.destroy()

        # 3. 空 result -> 拿不准就进「待确认」，不再假装是个类别
        root, app = real_app({"result": []}, tmp, "r3")
        check("空结果进待确认", app.classify_image(b"x") == ("待确认", "请复查"),
              app.classify_image(b"x"))
        root.destroy()

        # 4. 第 1 名是没配好的杂词，第 2 名能映射 -> 用第 2 名（真接口返回过的形状）
        root, app = real_app({"result": [{"keyword": "沙发", "score": 0.99}, {"keyword": "猫", "score": 0.8}]}, tmp, "r4")
        check("回退到可映射关键词", app.classify_image(b"x") == ("动物", "猫"), app.classify_image(b"x"))
        root.destroy()
        root, app = real_app({"result": [{"keyword": "沙发", "score": 0.34},
                                         {"keyword": "英国短毛猫", "score": 0.26}]}, tmp, "r4b")
        check("细粒度词按末字映射", app.classify_image(b"x") == ("动物", "猫"), app.classify_image(b"x"))
        root.destroy()
        # 4d. 优化后的配置表：细粒度词、单字中心语、抢词优先级
        for kw, want in (
                ("贵宾犬", ("动物", "犬")), ("猎犬", ("动物", "犬")),
                ("英国短毛猫", ("动物", "猫")), ("泰迪", ("动物", "泰迪")),
                ("车牌", ("交通", "车牌")), ("汽车牌照", ("交通", "牌照")),
                ("火车票", ("文档", "车票")),
                ("水果", ("美食", "水果")), ("奶茶", ("美食", "奶茶")),
                ("爆米花", ("美食", "爆米花")),
                ("水杯", ("家居", "水杯")), ("沙发", ("家居", "沙发")),
                ("上海", ("建筑", "上海")),
                ("笔记本电脑", ("数码", "笔记本电脑")),
                ("微信支付截图", ("文档", "截图")), ("身份证", ("文档", "身份证")),
        ):
            root, app = real_app({"result": [{"keyword": kw, "score": 0.9}]}, tmp, "r4d" + kw)
            check(f"配置词 {kw}", app.classify_image(b"x") == want, app.classify_image(b"x"))
            root.destroy()

        # 4e. 关键词全没配到 -> 用接口给的官方 root 兜底（root 只是弱证据）
        for kw, rt, want in (("水豚", "动物-哺乳动物", ("动物", "哺乳动物")),
                             ("冲锋衣", "商品-穿戴", ("服饰", "穿戴")),
                             ("某明星", "公众人物", ("人像", "公众人物")),
                             ("不明物体", "外星-未知", ("待确认", "请复查"))):
            root, app = real_app({"result": [{"keyword": kw, "score": 0.5, "root": rt}]},
                                 tmp, "r4e" + kw)
            got = app.classify_image(b"x")
            check(f"root 兜底 {kw}", got == want, got)
            root.destroy()

        # 5. 关键词和 root 都映射不上 -> 统一进「待确认/请复查」，不长随机文件夹
        root, app = real_app({"result": [{"keyword": "不明物体", "score": 0.77}]}, tmp, "r5")
        got = app.classify_image(b"x")
        check("未知关键词进待确认", got == ("待确认", "请复查"), got)
        root.destroy()

        # 5b. 背景大类要让位给主体：接口第 1 名是沙发这类同框物件时不能归到家居
        root, app = real_app({"result": [{"keyword": "靠垫", "score": 0.9, "root": "商品-家具"},
                                         {"keyword": "水豚", "score": 0.5, "root": "动物-哺乳动物"}]},
                             tmp, "r5b")
        got = app.classify_image(b"x")
        check("root 也讲主体优先", got == ("动物", "哺乳动物"), got)
        root.destroy()
        # 5c. 但只有背景物件的照片仍然要归进行业大类，不能被第二轮丢掉
        root, app = real_app({"result": [{"keyword": "靠垫", "score": 0.9, "root": "商品-家具"}]},
                             tmp, "r5c")
        got = app.classify_image(b"x")
        check("纯背景照片照样归类", got == ("家居", "家具"), got)
        root.destroy()

        # 6. EXIF / bytes EXIF / 无 EXIF 的年月
        root, app = real_app({"result": []}, tmp, "r6")
        pe = os.path.join(tmp, "exif.png"); make_image(pe, api_dt="2024:02:09 08:00:00")
        check("EXIF 年月正确", app.file_year_month(pe) == ("2024", "02"), app.file_year_month(pe))
        check("2月补零", app.file_year_month(pe)[1] == "02")
        check("bytes 型 EXIF 可解析", app.file_year_month(pe) is not None)
        pn = os.path.join(tmp, "plain.png"); make_image(pn)
        y, m = app.file_year_month(pn)
        check("无 EXIF 用文件时间兜底", y.isdigit() and len(m) == 2 and 1 <= int(m) <= 12, (y, m))
        root.destroy()

        # 7. 端到端：整理是把照片搬走，原地不留副本；重复那份不再发接口
        root, app = real_app({"result": [{"keyword": "树", "score": 0.9}]}, tmp, "r7")
        pd = os.path.join(tmp, "dup.png"); make_image(pd, api_dt="2024:02:09 08:00:00")

        def repo_dup():
            hits = [os.path.join(d, f) for d, _, fs in os.walk(app.target_dir)
                    for f in fs if f.startswith("dup")]
            return hits[0] if len(hits) == 1 else None

        app.process_file(pd)
        texts = drained(app, root)
        first = repo_dup()
        check("搬走只留一份", first is not None, first)
        check("原地已经空了", not os.path.exists(pd))
        check("日志走队列送达控件", "自动归类" in texts, texts.strip()[:60])
        check("第一次确实发了接口", len(app.client.calls) == 1, len(app.client.calls))

        # 上一版是复制，桌面上还留着双份：还原一份，这轮要认出重复并顺手收掉
        shutil.copy2(first, pd)
        app.process_file(pd)
        drained(app, root)
        check("重复的那次根本没发接口", len(app.client.calls) == 1, len(app.client.calls))
        check("原地那份重复的被删掉了", not os.path.exists(pd))
        check("仓库里还是只有一份", repo_dup() == first, repo_dup())
        check("重复算跳过不算新增", (app.new_count, app.dup_count) == (1, 1),
              (app.new_count, app.dup_count))

        # 同名同大小同时间、内容却不是同一张：不能当重复删掉
        data = bytearray(open(first, "rb").read())
        data[len(data) // 2] ^= 0xFF
        with open(pd, "wb") as f:
            f.write(bytes(data))
        st = os.stat(first)
        os.utime(pd, ns=(st.st_atime_ns, st.st_mtime_ns))
        app.process_file(pd)
        left = drained(app, root)
        check("内容不同不当重复删掉", os.path.exists(pd))
        check("仓库里没多出第三份", repo_dup() == first, repo_dup())
        check("这种时候要说清楚没动", "不是同一份" in left,
              [l for l in left.splitlines() if "dup" in l][-1][:60])
        root.destroy()

        # 8. worker 线程只入队，不碰控件
        root, app = real_app({"result": []}, tmp, "r8")
        errs = []

        def worker():
            try:
                for i in range(30):
                    app.log(f"线程消息{i}")
                app._ui_queue.put(("progress", 30, 30))
            except Exception as e:  # noqa: BLE001
                errs.append(f"{type(e).__name__}: {e}")

        t = threading.Thread(target=worker); t.start(); t.join(timeout=5)
        check("子线程发消息不异常", not errs, errs)
        drained(app, root)
        content = app.log_area.get("1.0", tk.END)
        check("30 条消息全部送达", content.count("线程消息") == 30, content.count("线程消息"))
        check("进度经队列更新状态条", app.status_label.cget("text") == "状态：正在整理（30/30）",
              app.status_label.cget("text"))
        check("进度条数字同步", app.progress_label.cget("text") == "已处理 30 / 30",
              app.progress_label.cget("text"))
        root.destroy()

        # 9. key.txt 查找顺序：exe 同级优先，且不会打印密钥
        root, app = real_app({"result": []}, tmp, "r9")
        cands = list(app.key_file_candidates())
        check("候选路径存在且有序", len(cands) >= 1 and all(p.endswith("key.txt") for p in cands), cands[:2])
        src = open(os.path.join(HERE, os.pardir, "src", "AI.py"), encoding="utf-8").read()
        check("错误提示不含密钥变量", "self.api_key" not in src.split("messagebox.showerror")[1][:400])
        root.destroy()

        # 10. 待整理清单：只收照片视频，仓库自己不能被再吞一遍
        root, app = real_app({"result": [{"keyword": "猫", "score": 0.9}]}, tmp, "r10")
        watch = os.path.join(tmp, "watch10")
        sub = os.path.join(watch, "2024相册")
        os.makedirs(sub, exist_ok=True)
        app.target_dir = os.path.join(watch, app.REPO_NAME)
        app.repo_name = os.path.basename(app.target_dir)
        os.makedirs(os.path.join(app.target_dir, "2024年"), exist_ok=True)
        for p in (os.path.join(watch, "a.jpg"), os.path.join(watch, "b.txt"),
                  os.path.join(watch, "~$lock.tmp"), os.path.join(watch, ".hidden.png"),
                  os.path.join(watch, "clip.mp4"), os.path.join(sub, "c.png"),
                  os.path.join(app.target_dir, "2024年", "already.jpg")):
            with open(p, "wb") as f:
                f.write(b"x")
        app.watch_dir = watch
        app.sub_var.set(False)
        flat = sorted(os.path.basename(p) for p in app.collect_files())
        check("平铺只收照片视频", flat == ["a.jpg", "clip.mp4"], flat)
        app.sub_var.set(True)
        deep = sorted(os.path.relpath(p, watch) for p in app.collect_files())
        check("含子文件夹但不碰仓库",
              deep == sorted([os.path.join("2024相册", "c.png"), "a.jpg", "clip.mp4"]), deep)
        check("仓库里的文件不是候选",
              not app.is_candidate("already.jpg", os.path.join(app.target_dir, "2024年", "already.jpg")))
        root.destroy()

        # 11. 配额/密钥类接口错误：整批停下并给中文说明，而不是每个文件刷一遍报错
        root, app = real_app({"error_code": 17, "error_msg": "Open api daily request limit reached"}, tmp, "r11")
        calls = []
        AI.messagebox = type("Box", (), {
            "showwarning": staticmethod(lambda title, msg: calls.append((title, msg))),
            "showinfo": staticmethod(lambda title, msg: calls.append((title, msg))),
            "showerror": staticmethod(lambda title, msg: calls.append((title, msg)))})
        app.watch_dir = os.path.join(tmp, "watch11")
        os.makedirs(app.watch_dir, exist_ok=True)
        files = []
        for name in (f"p{i}.png" for i in range(9)):
            p = os.path.join(app.watch_dir, name)
            make_image(p, api_dt="2024:02:09 08:00:00")
            files.append(p)
        events = []
        app.job_loop(files, False)
        while True:
            try:
                events.append(app._ui_queue.get_nowait())
            except queue.Empty:
                break
        kinds = [e[0] for e in events]
        check("配额错误整批停止", kinds == ["fatal"], kinds)
        # 三路一起问，第一个回音传回来时已经有几张在路上，这是并发的代价；
        # 要卡住的是「别把整 folders 问完」，那几种错误本来也不扣次数
        check("问一下就收手，没把整批问到底",
              app.API_WORKERS <= len(app.client.calls) < len(files), len(app.client.calls))
        check("剩下的照片留在原地没动", len(os.listdir(app.watch_dir)) == 9,
              len(os.listdir(app.watch_dir)))
        help_text = events[0][2] if events and events[0][0] == "fatal" else ""
        check("配额错误有中文说明", "今天" in help_text, help_text[:40])
        root.destroy()
        AI.messagebox = messagebox

        # 12. 设置持久化：下次打开还是她上次选的文件夹
        cfg = os.path.join(tmp, "cfg", "settings.json")
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        os.makedirs(os.path.join(tmp, "她的相册"), exist_ok=True)
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"watch_dir": os.path.join(tmp, "她的相册"),
                       "include_sub": True, "keep_monitoring": True}, f, ensure_ascii=False)
        real_path = AI.AutoMonitorApp.settings_path
        AI.AutoMonitorApp.settings_path = lambda self: cfg
        try:
            root, app = real_app({"result": []}, tmp, "r12")
            check("重启后记住文件夹", app.watch_dir == os.path.join(tmp, "她的相册"), app.watch_dir)
            check("重启后记住勾选", app.sub_var.get() and app.monitor_var.get())
            check("仓库固定在桌面",
                  os.path.normpath(app.init_target_dir) ==
                  os.path.normpath(os.path.join(app.desktop_dir(), "AI_自动整理仓库")),
                  app.init_target_dir)
            check("桌面路径真的存在", os.path.isdir(app.desktop_dir()), app.desktop_dir())
            check("界面控件都建好了", all(hasattr(app, n) for n in
                                        ("watch_var", "sub_var", "monitor_var", "progress",
                                         "progress_label", "status_label", "log_area",
                                         "btn_start", "btn_stop", "btn_desktop", "btn_choose",
                                         "btn_open", "path_box")))
            root.destroy()
            # 记着的文件夹已经没了（或被我在测试里删了）：别显示一个不存在的路径
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"watch_dir": os.path.join(tmp, "早删掉了"),
                           "include_sub": False, "keep_monitoring": False}, f, ensure_ascii=False)
            root, app = real_app({"result": []}, tmp, "r12b")
            check("记着的文件夹没了就退回桌面",
                  os.path.normpath(app.watch_dir) == os.path.normpath(app.desktop_dir()),
                  app.watch_dir)
            root.destroy()
        finally:
            AI.AutoMonitorApp.settings_path = real_path

        # 13. 一键整理桌面：只收桌面顶层，勾了「包括子文件夹」也不往下钻
        desk = os.path.join(tmp, "fake_desktop")
        buried_dir = os.path.join(desk, "照片夹")
        os.makedirs(buried_dir, exist_ok=True)
        real_desktop = AI.AutoMonitorApp.__dict__["desktop_dir"]
        AI.AutoMonitorApp.desktop_dir = staticmethod(lambda: desk)
        try:
            root, app = real_app({"result": [{"keyword": "猫", "score": 0.9}]}, tmp, "r13")
            for name in ("shot1.png", "shot2.png"):
                make_image(os.path.join(desk, name), api_dt="2024:02:09 08:00:00")
            make_image(os.path.join(buried_dir, "buried.png"), api_dt="2024:02:09 08:00:00")
            app.sub_var.set(True)
            app.watch_dir = desk
            top = sorted(os.path.basename(p) for p in app.collect_files("desktop"))
            check("桌面模式只收顶层", top == ["shot1.png", "shot2.png"], top)
            deep = sorted(os.path.basename(p) for p in app.collect_files("folder"))
            check("同一目录走文件夹模式会进子文件夹", "buried.png" in deep, deep)

            calls = []
            AI.messagebox = type("Box", (), {
                "showinfo": staticmethod(lambda title, msg: calls.append((title, msg))),
                "showwarning": staticmethod(lambda title, msg: calls.append((title, msg)))})
            picked = []
            app.watch_dir = os.path.join(tmp, "别的相册")
            app.watch_var.set(app.watch_dir)
            app.start_job = lambda source="folder": picked.append(source)
            app.sort_desktop()
            check("整理桌面按钮走桌面来源", picked == ["desktop"], picked)
            check("整理桌面把范围改成桌面",
                  os.path.normpath(app.watch_var.get()) == os.path.normpath(desk), app.watch_var.get())

            # 桌面这一层空了要说清楚，别让人以为程序坏了
            del app.start_job
            for name in list(os.listdir(desk)):
                p = os.path.join(desk, name)
                (shutil.rmtree if os.path.isdir(p) else os.remove)(p)
            app.sort_desktop()
            titles = [t for t, _ in calls]
            check("空桌面给的是桌面专属提示", titles == ["桌面上没有要整理的图片"], titles)
            check("提示里建议改用换文件夹", "换文件夹" in calls[0][1], calls[0][1][:50])
            AI.messagebox = messagebox
            root.destroy()
        finally:
            AI.AutoMonitorApp.desktop_dir = real_desktop

        # 14. 视觉改版：按钮停用态、状态条配色、日志按级别着色
        root, app = real_app({"result": []}, tmp, "r14")
        for btn in (app.btn_start, app.btn_desktop, app.btn_choose):
            check(f"{btn.cget('text')} 默认可点", str(btn["state"]) == tk.NORMAL, btn["state"])
        check("停止按钮默认停用", str(app.btn_stop["state"]) == tk.DISABLED, app.btn_stop["state"])
        app.set_running_ui(True)
        check("运行时开始键停用", str(app.btn_start["state"]) == tk.DISABLED)
        check("运行时桌面键停用", str(app.btn_desktop["state"]) == tk.DISABLED)
        check("运行时停止键可用", str(app.btn_stop["state"]) == tk.NORMAL)
        check("运行时停止键变红", app.btn_stop.cget("bg") == AI.RED, app.btn_stop.cget("bg"))
        app.set_running_ui(False)
        check("跑完恢复可点", str(app.btn_start["state"]) == tk.NORMAL
              and str(app.btn_stop["state"]) == tk.DISABLED)
        for message, want in (("✅ 自动归类: a.jpg", "ok"), ("♻️ a.jpg 仓库里已有同一份", "ok"),
                              ("⚠️ a.jpg 没能整理：坏了", "warn"),
                              ("接口错误 [17] 到达每天上限", "error"), ("按上层标签归类: x", None)):
            app.log_area.config(state="normal")
            app.log_area.delete("1.0", tk.END)
            app.log_area.config(state="disabled")
            app.append_log(message)
            tags = app.log_area.tag_names("1.0")
            check(f"日志着色 {message[:6]}", (want in tags) if want else not tags, tags)
        app.paint_status("状态：整理完成", "ok")
        check("状态条按 tone 上色",
              app.status_label.cget("bg") == AI.TONES["ok"][0]
              and app.status_label.cget("fg") == AI.TONES["ok"][1],
              (app.status_label.cget("bg"), app.status_label.cget("fg")))
        check("字体在系统里真的找得到", app.font_name in tkfont.families(root=root), app.font_name)
        check("进度条用上了自定义样式", "Sort" in str(app.progress.cget("style")),
              app.progress.cget("style"))

        # 高分屏上字号按点算，整套界面会整体长高；窗口高度必须跟着内容走，
        # 不然日志框会被挤成一条缝（之前写死 780 就是这个现象）。
        # 窗口是 withdraw 的，geometry 要等映射后才回读得到，所以直接记下它请求的值。
        root.update_idletasks()
        need_h, need_w = root.winfo_reqheight(), root.winfo_reqwidth()
        asked = []
        real_geometry = root.geometry

        def spy(spec=None):
            if spec:
                asked.append(spec)
                return real_geometry(spec)
            return real_geometry()

        root.geometry = spy
        app.fit_window()
        root.geometry = real_geometry
        given_w, given_h = (int(v) for v in re.match(r"(\d+)x(\d+)", asked[-1]).groups())
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        check("窗口宽度容得下全部内容", given_w >= need_w or given_w >= screen_w - 60,
              f"内容需要 {need_w}，给了 {given_w}")
        check("窗口高度容得下全部内容", given_h >= need_h or given_h >= screen_h - 90,
              f"内容需要 {need_h}，给了 {given_h}（屏幕 {screen_h}）")

        def walk(w):
            yield w
            for child in w.winfo_children():
                yield from walk(child)

        boxes = [w for w in walk(root) if w.winfo_class() == "Checkbutton"]
        check("勾选项还是两个", len(boxes) == 2, len(boxes))
        check("弃用画残的原生小方框", all(str(w.cget("indicatoron")) in ("0", "False") for w in boxes))
        # 初始勾选状态来自她上次的 settings.json，测试里先归零再验证两种显示
        app.sub_var.set(False)
        root.update()
        check("未勾选显示 ○", boxes[0].cget("text").startswith("○"), boxes[0].cget("text"))
        app.sub_var.set(True)
        root.update()
        check("勾选后变 ✓", boxes[0].cget("text").startswith("✓"), boxes[0].cget("text"))
        root.destroy()

        # 15. 第一轮搬空之后，第二轮只收上一版复制留下的双份：一个接口都不发
        root, app = real_app({"result": [{"keyword": "猫", "score": 0.9}]}, tmp, "r15")
        w15 = os.path.join(tmp, "watch15")
        os.makedirs(w15, exist_ok=True)
        for name in ("m1.png", "m2.png"):
            make_image(os.path.join(w15, name), api_dt="2024:02:09 08:00:00")
        app.watch_dir = w15
        app.sub_var.set(False)
        app.monitor_var.set(False)
        app.start_job()
        check("第一轮跑完", wait_job(app, root))
        first_text = app.log_area.get("1.0", tk.END)
        first_calls = len(app.client.calls)
        check("第一轮发了两张的额度", first_calls == 2, first_calls)
        check("汇总写明新增 2 个", "新增 2 个" in first_text, first_text.strip().splitlines()[-1][:70])
        check("整理完这个文件夹就空了", os.listdir(w15) == [], os.listdir(w15))
        # 上一版是复制，原地会留着双份：还原出来，看这轮怎么收
        for d, _, fs in os.walk(app.target_dir):
            for f in fs:
                if f.endswith(".png"):
                    shutil.copy2(os.path.join(d, f), os.path.join(w15, f))
        app.start_job()
        check("第二轮也跑完", wait_job(app, root))
        text = app.log_area.get("1.0", tk.END)
        check("第二轮一次接口都不发", len(app.client.calls) == first_calls, len(app.client.calls))
        check("汇总写明仓库里已有 2 个", "仓库里已有 2 个" in text, text.strip().splitlines()[-1][:70])
        check("原地那两份重复的也清掉了", os.listdir(w15) == [], os.listdir(w15))
        kept = [f for d, _, fs in os.walk(app.target_dir) for f in fs if f.endswith(".png")]
        check("仓库里还是只有那两张", sorted(kept) == ["m1.png", "m2.png"], kept)
        check("状态条说整理完成", "整理完成" in app.status_label.cget("text"),
              app.status_label.cget("text"))
        root.destroy()

        # 16. 跑着的时候点 X：先问一句，不同意就不关
        root, app = real_app({"result": []}, tmp, "r16")
        closed, asked = [], []
        real_destroy = root.destroy
        root.destroy = lambda *a: closed.append(1)
        AI.messagebox = type("Box", (), {
            "askyesno": staticmethod(lambda t, m: asked.append((t, m)) or False)})
        app.job_running = False
        app.monitoring = False
        app.on_close()
        check("空闲时点 X 直接关，不多问", bool(closed) and not asked, (closed, asked))
        del closed[:]
        app.job_running = True
        app.on_close()
        check("运行中点 X 先确认", len(asked) == 1 and "中断" in asked[0][1], asked[:1])
        check("不同意就不关窗口", not closed, closed)
        check("不同意时任务还在跑", app.job_running is True)
        AI.messagebox = type("Box", (), {
            "askyesno": staticmethod(lambda t, m: asked.append((t, m)) or True)})
        app.on_close()
        check("同意后标记停止", app.stop_requested is True)
        check("同意后窗口关闭", len(closed) == 1, closed)
        del asked[:]
        app.job_running = False
        app.monitoring = True
        app.on_close()
        check("只有监控在跑也要先确认", len(asked) == 1 and "监控" in asked[0][1], asked[:1])
        root.destroy = real_destroy
        AI.messagebox = messagebox
        root.destroy()

        # 17. 落盘：同盘直接改名搬走，办不成的时候原件一定还得在
        root, app = real_app({"result": []}, tmp, "r17")
        src = os.path.join(tmp, "s17.png")
        make_image(src)
        mtime17 = os.stat(src).st_mtime
        d17 = os.path.join(tmp, "dest17")
        os.makedirs(d17, exist_ok=True)
        app.move_to_repo(src, os.path.join(d17, "s17.png"))
        check("搬走了，原地没有副本", os.listdir(d17) == ["s17.png"] and not os.path.exists(src),
              os.listdir(d17))
        check("mtime 跟着走（拍摄月份和判重都靠它）",
              abs(os.stat(os.path.join(d17, "s17.png")).st_mtime - mtime17) < 1)
        src2 = os.path.join(tmp, "s17b.png")
        make_image(src2)
        blocker = os.path.join(d17, "busy.png")
        os.makedirs(blocker)
        try:
            app.move_to_repo(src2, blocker)
            check("目标被目录挡住时抛错", False, "没抛异常")
        except OSError:
            check("目标被目录挡住时抛错", True)
        check("搬不成时原件还在", os.path.exists(src2))
        check("仓库里也没留 .part", sorted(os.listdir(d17)) == ["busy.png", "s17.png"],
              sorted(os.listdir(d17)))
        root.destroy()

        # 18. 只有 iPhone 格式的文件夹：要说清「不是没照片，是读不了」
        root, app = real_app({"result": []}, tmp, "r18")
        w18 = os.path.join(tmp, "watch18")
        os.makedirs(os.path.join(w18, "子夹"), exist_ok=True)
        for rel in ("IMG_0001.heic", "IMG_0002.heic", "banner.webp", "notes.txt",
                    os.path.join("子夹", "deep.heic")):
            with open(os.path.join(w18, rel), "wb") as f:
                f.write(b"x")
        app.watch_dir = w18
        app.sub_var.set(False)
        counts = app.count_lookalikes("folder")
        check("数得出读不了的格式", "2 个 .heic" in counts and "1 个 .webp" in counts, counts)
        check("txt 不算照片", ".txt" not in counts, counts)
        app.sub_var.set(True)
        check("勾了子文件夹才往层里数", "3 个 .heic" in app.count_lookalikes("folder"),
              app.count_lookalikes("folder"))
        app.sub_var.set(False)
        shown = []
        AI.messagebox = type("Box", (), {"showinfo": staticmethod(lambda t, m: shown.append((t, m)))})
        app.start_job()
        title, body = shown[0]
        check("空文件夹弹窗点名 .heic", ".heic" in body, body[:70])
        check("给出 iPhone 兼容性设置办法", "兼容性最好" in body, body[:120])
        check("还是提醒可以勾子文件夹", "包括子文件夹" in body)
        check("弹窗标题没改", title == "这里没有可整理的照片", title)
        desktop_text = app.empty_folder_text("C:\\x", "", "desktop")
        check("桌面版文案指向换文件夹", "换文件夹" in desktop_text and "另外" not in desktop_text,
              desktop_text[:80])
        AI.messagebox = messagebox
        root.destroy()

        # 19. 证据分投票：真实接口返回过的那只猫，第 1 名是背景里的沙发，
        # 但同类四个词加起来才是动物 —— 只按名次归就会归错。
        cat_items = [{"keyword": "沙发", "score": 0.33983},
                     {"keyword": "英国短毛猫", "score": 0.259667},
                     {"keyword": "小狗", "score": 0.174784},
                     {"keyword": "短毛家猫", "score": 0.086882},
                     {"keyword": "欧洲短毛猫", "score": 0.007024}]
        root, app = real_app({"result": cat_items}, tmp, "r19")
        got = app.classify_image(b"x")
        check("真实猫照返回按动物归类", got == ("动物", "猫"), got)
        evidence = app.evidence_of(cat_items)
        check("同类证据是累加的",
              evidence["动物"][0] > evidence["家居"][0] * 2,
              {k: round(v[0], 3) for k, v in evidence.items()})
        root.destroy()

        # 19b. 整张画面都是背景物件时，还是要照实归类，不能被折扣打掉
        root, app = real_app({"result": [{"keyword": "沙发", "score": 0.34},
                                         {"keyword": "靠垫", "score": 0.20}]}, tmp, "r19b")
        got = app.classify_image(b"x")
        check("纯背景物件照样归类", got == ("家居", "沙发"), got)
        root.destroy()

        # 19c. 强度三档：精确词盖掉联想词（热狗不是狗、奶茶杯不是杯子、动物园不是动物），
        # 单字词只在末尾算（猫粮没证据，就别硬归成猫）
        for kw, want in (("热狗", ("美食", "热狗")), ("奶茶杯", ("美食", "奶茶杯")),
                         ("动物园", ("活动", "动物园")), ("猫粮", ("待确认", "请复查"))):
            root, app = real_app({"result": [{"keyword": kw, "score": 0.9}]}, tmp, "r19c" + kw)
            got = app.classify_image(b"x")
            check(f"强度分档 {kw}", got == want, got)
            root.destroy()

        # 19d. 分数太低不硬归；接口偶尔不给 score 时按名次保底，不能整批进待确认
        root, app = real_app({"result": [{"keyword": "猫", "score": 0.03}]}, tmp, "r19d")
        check("证据太薄进待确认", app.classify_image(b"x") == ("待确认", "请复查"),
              app.classify_image(b"x"))
        root.destroy()
        root, app = real_app({"result": [{"keyword": "猫"}]}, tmp, "r19e")
        check("没给分数也照样认", app.classify_image(b"x") == ("动物", "猫"),
              app.classify_image(b"x"))
        root.destroy()

        # 19f. 拿不准的端到端：落「待确认」目录 + 接口原话写进清单，汇总报数量
        root, app = real_app({"result": [{"keyword": "不明物体", "score": 0.6, "root": "外星-未知"},
                                         {"keyword": "某某", "score": 0.02}]}, tmp, "r19f")
        w19 = os.path.join(tmp, "watch19")
        os.makedirs(w19, exist_ok=True)
        make_image(os.path.join(w19, "怪东西.png"), api_dt="2024:02:09 08:00:00")
        app.watch_dir = w19
        app.sub_var.set(False)
        app.monitor_var.set(False)
        app.start_job()
        check("待确认这一轮跑完", wait_job(app, root))
        text = app.log_area.get("1.0", tk.END)
        landed = [os.path.relpath(os.path.join(d, f), app.target_dir)
                  for d, _, fs in os.walk(app.target_dir) for f in fs]
        check("拿不准的落在待确认目录",
              any("待确认" in p and p.endswith("怪东西.png") for p in landed), landed)
        body = ""
        note_path = os.path.join(app.target_dir, "待确认清单.txt")
        if os.path.exists(note_path):
            with open(note_path, encoding="utf-8") as f:
                body = f.read()
        check("清单里记了文件名", "怪东西.png" in body, body[:80])
        check("清单带分数和官方标签", "0.60" in body and "外星-未知" in body, body[:80])
        check("汇总写明几个待确认", "1 个待确认" in text, text.strip().splitlines()[-1][:70])
        check("日志给了清单的位置", "待确认清单.txt" in text, text.strip()[-120:])
        root.destroy()

        # 20. 截图不用发接口：文件名写着截图，或者像素就是截屏；照片该问还是要问
        from PIL import Image, ImageDraw

        def chat_shot(path, w=1080, h=2340):
            img = Image.new("RGB", (w, h), (250, 250, 250))
            draw = ImageDraw.Draw(img)
            draw.rectangle([0, 0, w, 70], fill=(20, 20, 20))
            draw.rectangle([0, h - 180, w, h], fill=(35, 35, 35))
            for i in range(6):
                draw.rectangle([60, 300 + i * 160, 700, 340 + i * 160], fill=(90, 90, 90))
            img.save(path)

        root, app = real_app({"result": [{"keyword": "猫", "score": 0.9}]}, tmp, "r20")
        w20 = os.path.join(tmp, "watch20")
        os.makedirs(w20, exist_ok=True)
        chat_shot(os.path.join(w20, "微信截图_20240301.png"))
        chat_shot(os.path.join(w20, "IMG_0001.png"))
        Image.frombytes("RGB", (600, 600), os.urandom(600 * 600 * 3)).save(
            os.path.join(w20, "photo.png"))
        app.watch_dir = w20
        app.sub_var.set(False)
        app.monitor_var.set(False)
        app.start_job()
        check("截图这一轮跑完", wait_job(app, root))
        text = app.log_area.get("1.0", tk.END)
        rel = sorted(os.path.relpath(os.path.join(d, f), app.target_dir)
                     for d, _, fs in os.walk(app.target_dir) for f in fs)

        def where(name):
            return next((p for p in rel if p.endswith(name)), "")

        check("文件名写着截图就免检", "文档" in where("微信截图_20240301.png"),
              where("微信截图_20240301.png"))
        check("像素特征是截屏也免检", where("IMG_0001.png").endswith(
            os.path.join("文档", "屏幕截图", "IMG_0001.png")), where("IMG_0001.png"))
        check("满屏噪点那张还是问了接口", len(app.client.calls) == 1, len(app.client.calls))
        check("免检那张归到了动物", where("photo.png").endswith(
            os.path.join("动物", "猫", "photo.png")), where("photo.png"))
        check("免检的日志说不花接口次数", "没花接口次数" in text,
              [line for line in text.splitlines() if "没花接口" in line][:1])
        root.destroy()

        # 21. 跨盘（U 盘、移动硬盘）改不了名，就退回「复制 → 核对 → 删原件」，
        #     任何一步不对都不许把照片弄丢
        root, app = real_app({"result": []}, tmp, "r21")
        d21 = os.path.join(tmp, "dest21")
        os.makedirs(d21, exist_ok=True)
        real_replace, real_copy, real_remove = os.replace, shutil.copy2, os.remove

        def cross_disk(a, b):
            # 只有「从 U 盘改名进仓库」这一步会失败，仓库内部的改名照样能做
            if not str(a).endswith(".part"):
                raise OSError(17, "跨盘符不能直接改名")
            return real_replace(a, b)

        src21 = os.path.join(tmp, "u21.png")
        make_image(src21)
        size21 = os.path.getsize(src21)
        os.replace = cross_disk
        try:
            app.move_to_repo(src21, os.path.join(d21, "u21.png"))
        finally:
            os.replace = real_replace
        check("跨盘也搬过去了", os.path.exists(os.path.join(d21, "u21.png")) and not os.path.exists(src21))
        check("跨盘搬过去的是完整一张", os.path.getsize(os.path.join(d21, "u21.png")) == size21)

        src22 = os.path.join(tmp, "half.png")
        make_image(src22)
        size22 = os.path.getsize(src22)

        def half_way(a, b):
            with open(a, "rb") as fi, open(b, "wb") as fo:
                fo.write(fi.read(8))          # 模拟复制到一半断电

        os.replace, shutil.copy2 = cross_disk, half_way
        raised = False
        try:
            app.move_to_repo(src22, os.path.join(d21, "half.png"))
        except OSError:
            raised = True
        finally:
            os.replace, shutil.copy2 = real_replace, real_copy
        check("只复制了一半就报错", raised)
        check("报错时原件一张字节都没少",
              os.path.exists(src22) and os.path.getsize(src22) == size22)
        check("半成品 .part 没留在仓库里", os.listdir(d21) == ["u21.png"], os.listdir(d21))

        src23 = os.path.join(tmp, "ro.png")
        make_image(src23)
        os.replace, os.remove = cross_disk, lambda p: (_ for _ in ()).throw(OSError(13, "被占用"))
        try:
            app.move_to_repo(src23, os.path.join(d21, "ro.png"))
            blew_up = False
        except OSError:
            blew_up = True
        finally:
            os.replace, os.remove = real_replace, real_remove
        text = drained(app, root)
        check("仓库里有这一份", os.path.exists(os.path.join(d21, "ro.png")))
        check("原地那份删不掉只算警告", not blew_up and "删不掉" in text,
              [l for l in text.splitlines() if "ro.png" in l][-1][:60])
        root.destroy()

        # 22. 相机原图（十几 MB）：发接口前先压小，仓库里搬走的必须还是原图；
        #     「这一张图自己的问题」不能把一整批带走
        root, app = real_app({"result": [{"keyword": "猫", "score": 0.99}]}, tmp, "r22")
        app.client = ByteClient({"result": [{"keyword": "猫", "score": 0.99}]})
        limit = app.SEND_MAX_BYTES

        ov_big = os.path.join(tmp, "ov_big.jpg")
        big_photo(ov_big)
        big_raw = open(ov_big, "rb").read()
        check("测试用的大图真的超了接口上限", len(big_raw) > limit, f"{len(big_raw) // 1000} KB")
        app.process_file(ov_big)
        check("发出去的那份压到了上限以内", len(app.client.sent[-1]) <= limit,
              f"{len(app.client.sent[-1]) // 1000} KB")
        with Image.open(io.BytesIO(app.client.sent[-1])) as sent_img:
            check("发出去的那份长边不超过 1024", max(sent_img.size) <= app.SEND_MAX_SIDE,
                  sent_img.size)
        check("大图照样搬进仓库，原地不留副本", not os.path.exists(ov_big))
        moved = repo_files(app)
        check("仓库里只多了一张", len(moved) == 1, moved)
        check("仓库里那份是原图，一个字节都没改",
              os.path.getsize(moved[0]) == len(big_raw) and open(moved[0], "rb").read() == big_raw,
              os.path.getsize(moved[0]) if moved else None)
        check("压小过的张数会计进汇总",
              app.shrunk_count == 1 and "压小" in app.job_summary(), app.job_summary())

        ov_small = os.path.join(tmp, "ov_small.jpg")
        make_image(ov_small, size=(900, 600))
        small_raw = open(ov_small, "rb").read()
        app.process_file(ov_small)
        check("小图原样发出去，不白压一遍", app.client.sent[-1] == small_raw)
        check("小图不算压小", app.shrunk_count == 1)

        ov_junk = os.path.join(tmp, "ov_junk.jpg")
        with open(ov_junk, "wb") as f:
            f.write(os.urandom(limit + 2048))
        app.process_file(ov_junk)
        check("大得读不开的文件原样发一次，让接口自己表态",
              len(app.client.sent[-1]) == limit + 2048, len(app.client.sent[-1]))

        # 图片自身的错误（216xxx 一族）：这一张失败，后面的照常跑
        check("216xxx 不当成整批的致命错误", not AI.ApiError(216400, "Invalid image").fatal)
        check("额度/密钥类错误仍然是致命的", AI.ApiError(17, "limit").fatal
              and AI.ApiError(4, "key").fatal)
        root2, app2 = real_app({"error_code": 216400, "error_msg": "Invalid image size"}, tmp, "r22b")
        watch22 = os.path.join(tmp, "watch22b")
        os.makedirs(watch22, exist_ok=True)
        names = [f"b{i}.jpg" for i in range(4)]
        for name in names:
            make_image(os.path.join(watch22, name), size=(300, 200))
        app2.job_loop([os.path.join(watch22, n) for n in names], False)
        events = queued(app2)
        kinds = [e[0] for e in events]
        lines = [e[1] for e in events if e[0] == "log"]
        check("一张图的接口错误没停整批", "fatal" not in kinds and kinds.count("progress") == 4, kinds)
        check("四张各自记了一笔没能整理", app2.fail_count == 4, app2.fail_count)
        check("失败的照片还在原地，没弄丢", sorted(os.listdir(watch22)) == sorted(names),
              os.listdir(watch22))
        check("说清是哪一张没弄成",
              sum("没能整理：接口错误 [216400]" in line for line in lines) == 4, lines[:1])
        root2.destroy()

        # 23. 归类准确率：全部用她那份「待确认清单」里记下的真实返回，一张都不重跑接口
        root, app = real_app({"result": []}, tmp, "r23")

        def sort_of(*pairs):
            return app.decide([{"keyword": k, "score": s, "root": r}
                               for k, s, r in pairs])[:2]

        # 0.00 就是零分。以前当成「接口没给分」兜了 0.10，废词能把 0.60 的正主顶掉
        got = sort_of(("室内一角", 0.08, "商品-室内"), ("书本", 0.00, "书本-课本"))
        check("0.00 的废词不再顶掉 0.08 的正主", got == ("家居", "室内一角"), got)
        got = sort_of(("绘画", 0.60, "艺术-绘画"), ("图画", 0.43, "艺术-绘画"),
                      ("工笔画", 0.30, "艺术-绘画"), ("素描", 0.13, "艺术-绘画"),
                      ("书本", 0.00, "书本-课本"))
        check("书画作品进「艺术」，不再算证据不足", got == ("艺术", "绘画"), got)

        # 满屏都是家具、没有别的主角时，家居不该被背景折扣打到「证据不足」
        got = sort_of(("座椅", 0.09, "商品-家具"), ("屏幕截图", 0.07, "非自然图像-屏幕截图"),
                      ("台灯", 0.05, "商品-灯具"), ("椅子", 0.02, "商品-家具"),
                      ("保龄球馆", 0.00, "人物活动-体育活动"))
        check("整屏都是家具的室内照归家居，不扔进待确认", got[0] == "家居", got)

        # 但照片确实有主体时，同框的沙发还得让位
        got = sort_of(("沙发", 0.95, "商品-家具"), ("英国短毛猫", 0.90, "动物-哺乳动物"))
        check("猫照里的背景沙发照样让位", got == ("动物", "猫"), got)

        # 关键词一个都没命中，才轮到官方 root 兜底
        got = sort_of(("桌球馆", 0.30, "人物活动-体育活动"))
        check("没见过的词由官方 root 接住", got == ("活动", "体育活动"), got)
        got = sort_of(("不明物体", 0.90, "商品-查无此族"))
        check("词和 root 都不认得才进待确认", got == ("待确认", "请复查"), got)
        root.destroy()

        # 24. 三路并发问接口：快慢不再一张等一张，但落盘、进度、日志仍旧按提交顺序
        root, app = real_app({"result": []}, tmp, "r24")
        app.client = SlowClient(slow=0.4)
        watch24 = os.path.join(tmp, "watch24")
        os.makedirs(watch24, exist_ok=True)
        # 前三张是「慢的那类」：串行问要 1.2 秒，并发问只要 0.4 秒
        shapes = [(100, 500), (100, 500), (100, 500), (500, 100)]
        paths = []
        for i, shape in enumerate(shapes):
            p = os.path.join(watch24, f"x{i}.jpg")
            make_image(p, api_dt="2024:02:09 08:00:00", size=shape)
            paths.append(p)
        started = time.time()
        app.job_loop(paths, False)
        took = time.time() - started
        events = queued(app)
        lines = [e[1] for e in events if e[0] == "log"]
        order = [l.split(": ")[1].split(" ->")[0] for l in lines if "自动归类" in l]
        check("落盘还是提交顺序", order == [f"x{i}.jpg" for i in range(4)], order)
        check("进度一格一格往前，不回退",
              [e[1] for e in events if e[0] == "progress"] == [1, 2, 3, 4],
              [e[1] for e in events if e[0] == "progress"])
        check("确实有几张在同时问", app.client.peak >= 2, f"{app.client.peak} 张并发")
        check("慢照片没把整批拖成一串", took < 0.4 * len(shapes) * 0.8, f"{took:.2f} 秒")
        check("并发之后一张都没弄丢", len(repo_files(app)) == 4, repo_files(app))
        root.destroy()

        # 25. 错误码 18 只是问得太快：退几秒同一张再问，不该停整批、也不该把照片丢掉
        root, app = real_app({"result": [{"keyword": "猫", "score": 0.9}]}, tmp, "r25")
        app.RETRY_WAITS = (0.0, 0.0, 0.0)          # 测试里不等真秒，只走那几趟重试
        watch25 = os.path.join(tmp, "watch25")
        os.makedirs(watch25, exist_ok=True)
        q18 = os.path.join(watch25, "q18.jpg")
        make_image(q18, api_dt="2024:02:09 08:00:00")
        flaky = FlakyClient({"result": [{"keyword": "猫", "score": 0.9}]}, fail_times=2)
        app.client = flaky
        app.job_loop([q18], False)
        kinds = [e[0] for e in queued(app)]
        check("问得太快会自己重试，不用她再点一次",
              "fatal" not in kinds and app.new_count == 1 and not os.path.exists(q18), kinds)
        check("一共问了三次：两次限流一次成功", flaky.tries == 3, flaky.tries)

        q18b = os.path.join(watch25, "q18b.jpg")
        make_image(q18b, api_dt="2024:02:09 08:00:00")
        app.client = FlakyClient({"error_code": 18, "error_msg": "qps"}, fail_times=99)
        app.job_loop([q18b], False)
        events = queued(app)
        check("一直限流还是会把整批停下来说人话",
              [e[0] for e in events] == ["fatal"] and "太快" in events[0][2],
              events[:1])
        check("试够了才放弃，不是问一次就撤", app.client.tries == 4, app.client.tries)
        check("停下来的照片留在原地", os.path.exists(q18b))
        root.destroy()

        # 26. 停止 / 监控 / 误删：线程收尾和「唯一一份照片」的安全
        cat = {"result": [{"keyword": "猫", "score": 0.9}]}

        def fresh(name, count, client=None):
            root, app = real_app(cat, tmp, name)
            app.watch_dir = os.path.join(tmp, "watch_" + name)
            os.makedirs(app.watch_dir)
            for i in range(count):
                make_image(os.path.join(app.watch_dir, f"p{i}.jpg"), size=(200 + i, 100))
            app.sub_var.set(False)
            app.monitor_var.set(False)
            app.POLL_SECONDS = 0.1
            app.client = client or app.client
            return root, app

        def pump(root, until, seconds=8):
            end = time.time() + seconds
            while time.time() < end and not until():
                root.update()
                time.sleep(0.02)
            return until()

        def threads(target):
            return sum(getattr(getattr(t, "_target", None), "__name__", "") == target
                       for t in threading.enumerate())

        root, app = fresh("r26a", 16, SlowClient())
        for name in os.listdir(app.watch_dir):      # 竖图才慢，留出按停止的时间
            make_image(os.path.join(app.watch_dir, name), size=(100, 200))
        app.start_job()
        pump(root, lambda: False, 0.2)
        app.stop_everything()
        check("停止后收尾没完，开始键先不放开",
              app.job_running and str(app.btn_start["state"]) == tk.DISABLED)
        app.start_job()
        check("这时再点开始也不会多出一条线程", threads("job_loop") == 1, threads("job_loop"))
        check("收尾完了开始键恢复", pump(root, lambda: not app.job_running)
              and str(app.btn_start["state"]) == tk.NORMAL)
        check("停止没有造成失败，剩下的还在原地",
              app.fail_count == 0 and app.new_count + len(os.listdir(app.watch_dir)) == 16,
              (app.new_count, app.fail_count))
        root.destroy()

        root, app = fresh("r26b", 4, StubClient({"error_code": 17, "error_msg": "daily"}))
        AI.messagebox = type("Box", (), {"showwarning": staticmethod(lambda *a: None),
                                         "showinfo": staticmethod(lambda *a: None)})
        app.start_job()
        wait_job(app, root)
        text = app.log_area.get("1.0", tk.END)
        check("额度用完时日志不说「整理完成」", "整理完成" not in text and "中途停下" in text)
        root.destroy()

        root, app = fresh("r26c", 20, StubClient(NetDown("offline")))
        app.start_job()
        wait_job(app, root)
        check("断网连着失败几张就停，不把整批挨个试完", len(app.client.calls) < 20,
              len(app.client.calls))
        check("断网时照片都在原地", len(os.listdir(app.watch_dir)) == 20)
        AI.messagebox = messagebox
        root.destroy()

        root, app = fresh("r26d", 4, SlowClient())
        make_image(os.path.join(app.watch_dir, "p0.jpg"), size=(100, 200))
        app.monitor_var.set(True)
        app.start_job()
        late = os.path.join(app.watch_dir, "late.jpg")
        make_image(late, size=(300, 100))
        check("整理期间新存的由监控接手", pump(root, lambda: not os.path.exists(late)))
        make_image(late, size=(310, 100))
        check("同名的第二张也会收", pump(root, lambda: not os.path.exists(late)))
        whole = os.path.join(tmp, "whole26.jpg")
        big_photo(whole, 300)
        with open(whole, "rb") as f:
            data = f.read()
        half = os.path.join(app.watch_dir, "half.jpg")
        step = len(data) // 20 + 1
        with open(half, "wb") as f:
            for i in range(0, len(data), step):
                f.write(data[i:i + step])
                f.flush()
                pump(root, lambda: False, 0.05)
            check("还在写的文件先不碰", os.path.exists(half))
        check("写完了再收", pump(root, lambda: not os.path.exists(half)))
        app.stop_everything()
        check("监控停止后线程真的退了",
              pump(root, lambda: threads("monitor_loop") == 0
                   and str(app.btn_start["state"]) == tk.NORMAL))

        kept = repo_files(app)[0]
        app.repo_index = None
        app.already_in_repo(kept)
        check("指到仓库里那一份自己时绝不删", os.path.exists(kept), kept)
        root.destroy()

        root, app = fresh("r26e", 0)
        wide = os.path.join(app.watch_dir, "wide.jpg")
        make_image(wide, size=(9000, 1200))
        with Image.open(io.BytesIO(app.read_for_api(wide))) as img:
            check("字节不大但太宽的图也会缩", max(img.size) <= app.SEND_MAX_SIDE, img.size)
        root.destroy()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n通过 {len(PASS)} / 失败 {len(FAIL)}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
