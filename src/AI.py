import io
import json
import os
import random
import sys
import shutil
import threading
import time
import queue
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tkinter import filedialog, messagebox, scrolledtext, ttk

from aip import AipImageClassify
from PIL import Image
from requests.exceptions import RequestException

# 接口错误码 -> 给非技术用户看的一句话。没列出来的码只报原始信息。
API_HELP = {
    "4": "百度那边暂时忙不过来（集群超限额），和密钥无关，过几分钟再点「开始整理」。",
    "6": "这个应用没有开通图像识别的权限，请到百度智能云控制台编辑应用，勾选对应接口。",
    "14": "密钥没通过验证，请检查 key.txt 的三行对不对、是不是同一个应用的。",
    "17": "今天的接口免费次数用完了，明天再用，或者在控制台领取更多额度。",
    "18": "请求太快了，稍等几秒再点「开始整理」。",
    "19": "接口的总额度用完了，请到百度智能云控制台查看或领取更多额度。",
    "110": "身份令牌无效，请检查 key.txt 的三行是不是同一个应用的。",
    "111": "身份令牌过期了，重新打开程序再试一次。",
}
NETWORK_HELP = "连不上百度的识别接口，请检查网络。没整理的照片都还在原地，网好了再点「开始整理」。"


def is_network_error(e):
    """连不上网有两种样子：SDK 把超时包成错误码 SDK108，其余（断网、DNS）直接抛 requests 异常。"""
    return isinstance(e, RequestException) or (isinstance(e, ApiError) and e.code == "SDK108")


class ApiError(RuntimeError):
    """接口返回 error_code 时抛出。

    只有 API_HELP 里列过的那几种（密钥、授权、当天额度、请求太快）才值得停下整批；
    剩下的 216xxx 那一族是「这一张图自己的问题」，跳过它继续跑完才对 ——
    一张图发不出去，不该把后面几百张一起带走。
    """

    def __init__(self, code, message):
        super().__init__(f"接口错误 [{code}] {message}")
        self.code = str(code)
        self.fatal = self.code in API_HELP
        self.help = API_HELP.get(self.code, "")


VERSION = "4.7"
SETTINGS_DIR = "AI_PhotoSorter"

# 浅色配色：tk 默认的 3D 灰控件在 Win11 上很突兀，统一换成白卡片 + 一个主色。
BG = "#EEF2F7"          # 窗口底色
CARD = "#FFFFFF"       # 面板底色
LINE = "#D7DEE8"       # 描边
TEXT = "#1F2937"
MUTED = "#6B7280"
ACCENT = "#2563EB"
ACCENT_HOVER = "#1D4ED8"
GREEN = "#16A34A"
GREEN_HOVER = "#15803D"
RED = "#DC2626"
GREY_BTN = "#E2E8F0"   # 停用态按钮底色

# 状态条的颜色对（背景 / 文字），线程只往队列里丢 tone 名字
TONES = {
    "idle": ("#FEF3C7", "#92400E"),
    "run": ("#DBEAFE", "#1E40AF"),
    "ok": ("#DCFCE7", "#166534"),
    "warn": ("#FDE68A", "#92400E"),
    "error": ("#FEE2E2", "#991B1B"),
}


class AutoMonitorApp:
    REPO_NAME = "AI_自动整理仓库"
    IMAGE_EXT = (".jpg", ".jpeg", ".png")
    VIDEO_EXT = (".mp4", ".mov")
    # 看着是照片、本程序却读不了的格式。空文件夹时提一句，别让人以为程序坏了。
    LOOKALIKE_EXT = (".heic", ".heif", ".webp", ".gif", ".bmp", ".tif", ".tiff")

    # 归类不靠「第 1 名是谁」，靠每个大类累计的证据分。实测一张猫照返回的是
    # 沙发 0.34 / 英国短毛猫 0.26 / 小狗 0.17 / 短毛家猫 0.087 / 欧洲短毛猫 0.007：
    # 单条最高是背景，同类加起来却是动物 0.52 对家居 0.34，只按名次就会归错。
    STRENGTH_WEIGHT = (0.5, 0.85, 1.0)   # 匹配强度：词只在中间出现 / 是中心语 / 完全一样
    SCENE_PENALTY = 0.45                 # 家居·数码·服饰常常只是主体的背景
    ROOT_WEIGHT = 0.6                    # 官方层级标签只说「大致哪一族」，比关键词弱
    NO_SCORE_FLOOR = 0.10                # 接口偶尔不给 score，按名次留一点底（够归类）
    LOW_EVIDENCE = 0.08                  # 证据加不到这个数就别硬归，进「待确认」
    AMBIGUOUS_RATIO = 0.6                # 第二名逼近第一名才提一句，免得日志全是噪音
    REVIEW_CAT = "待确认"
    REVIEW_LEAF = "请复查"
    REVIEW_NOTE = "待确认清单.txt"
    # 截图是最常见、又完全不用花额度就能认定的东西
    SCREENSHOT_WORDS = ("截图", "截屏", "屏幕快照", "screenshot", "screen_shot", "screen shot")
    MAX_SHOT_COLORS = 5000               # 缩略图颜色超过这个数就是照片，不是界面
    # 接口限的是 base64 **之后** 4 MB，编码会胀 1.34 倍，原始字节就得卡在 2.9 MB 以内。
    # 相机原图动辄十几 MB（实测一个相册中位 13.9 MB），不压小就一张都发不出去。
    SEND_MAX_BYTES = 2_900_000
    SEND_MAX_SIDE = 1024                 # 识图看的是画面内容，长边 1024 足够归类
    # 除了字节数，接口还限长边。官方两页文档口径不一（接口页 8192、错误码页 4096），取严的那个
    API_MAX_SIDE = 4096

    # 问接口要在网上等一秒多，一张一张问的话 400 张就是十几分钟全花在等回音上。
    # 三路一起问，落盘仍按原来的顺序，速度差不多快三倍。
    API_WORKERS = 3
    QPS_CODE = "18"                      # 只是问得太快，退几秒重试，不该停整批
    RETRY_WAITS = (1.0, 2.5, 6.0)        # 三路并发容易撞上限，重试之间错开
    NETWORK_FAIL_LIMIT = 3               # 连着这么多张都连不上网，就别把剩下的挨个试一遍了
    POLL_SECONDS = 3                     # 监控时隔多久看一次文件夹

    def __init__(self, root):
        self.root = root
        self.root.title("AI 照片整理助手")
        self.root.geometry("900x780")
        self.root.minsize(860, 700)
        self.root.configure(bg=BG, padx=16, pady=14)
        self.font_name = self.pick_font()

        if not self.load_keys():
            return

        self.client = AipImageClassify(self.app_id, self.api_key, self.secret_key)

        # 大类 -> 关键词。接口返回的是细粒度词（英国短毛猫、微信支付截图），所以这里
        # 既要有单字中心语（猫/犬/裙，按末字匹配），也要有常见细词直接命中。
        self.category_map = {
            "人像": ["人物", "人像", "自拍", "合影", "全家福", "证件照", "女孩", "男孩",
                    "女人", "男人", "婴儿", "宝宝", "儿童", "学生", "孕妇", "婚纱照",
                    "模特", "运动员", "人脸", "写真", "艺术照", "女士", "男士", "女子",
                    "母子", "父子", "亲子", "情侣", "新娘", "新郎", "闺蜜", "小朋友",
                    "小孩", "集体照", "新生儿", "幼儿园"],
            "动物": ["猫", "狗", "犬", "鸟", "鸟类", "鱼", "马", "牛", "羊", "鸡", "鸭", "兔",
                    "宠物", "动物", "鹦鹉", "仓鼠", "乌龟", "泰迪", "金毛", "柯基",
                    "萨摩耶", "拉布拉多", "柴犬", "哈士奇", "博美", "布偶猫",
                    "狸花猫", "橘猫", "老虎", "狮子", "大象", "熊猫", "猴子", "蝴蝶",
                    "蜜蜂", "松鼠", "恐龙", "兔子", "猫咪", "狗狗", "小猫", "英短",
                    "美短", "金渐层", "蓝猫", "缅因猫", "暹罗猫", "狐狸", "猪", "狼",
                    "熊", "蛇", "虫", "海豚", "鲸鱼", "鲨鱼", "螃蟹", "天鹅", "鹰"],
            "植物": ["花", "花朵", "玫瑰", "向日葵", "郁金香", "百合", "菊花", "荷花",
                    "樱花", "桃花", "牡丹", "多肉", "盆栽", "绿植", "仙人掌", "花园",
                    "树", "树叶", "森林", "草地", "麦田", "水稻", "蘑菇", "枫叶",
                    "银杏", "草坪", "灌木", "花盆", "油菜花", "竹林", "果园"],
            "风景": ["风景", "自然风光", "天空", "云朵", "白云", "日出", "日落", "晚霞",
                    "彩虹", "雪山", "雪景", "山顶", "山峰", "草原", "沙漠", "海滩",
                    "海岛", "湖水", "河流", "瀑布", "星空", "夜景", "田园", "田野",
                    "夕阳", "云海", "湖泊", "海边", "沙滩", "公园", "乡村", "农村",
                    "梯田", "冰川", "江边", "冰雪", "大雪", "山峦", "山脉"],
            "建筑": ["建筑", "楼房", "高楼", "房屋", "别墅", "桥", "塔", "故宫", "长城",
                    "天坛", "教堂", "寺庙", "亭子", "牌坊", "纪念碑", "城市", "街道",
                    "上海", "北京", "天际线", "室内装修", "工地", "房子", "平房",
                    "木屋", "民宿", "酒店", "写字楼", "摩天大楼", "城墙", "胡同",
                    "小区", "桥梁", "沙盘", "城市规划", "规划图", "地块分布图", "效果图"],
            "交通": ["汽车", "轿车", "越野车", "公交车", "出租车", "卡车", "货车",
                    "摩托车", "电动车", "自行车", "共享单车", "火车", "高铁", "地铁",
                    "飞机", "机场", "轮船", "码头", "停车场", "公路", "铁路", "隧道",
                    "车牌", "牌照", "方向盘", "轮胎", "面包车", "踏板车", "车轮",
                    "红绿灯", "交通灯", "道路", "车站", "高铁站"],
            "美食": ["美食", "食物", "餐厅", "菜肴", "家常菜", "火锅", "烧烤", "寿司",
                    "面条", "饺子", "包子", "馒头", "米饭", "炒饭", "披萨", "汉堡",
                    "三明治", "沙拉", "早餐", "零食", "坚果", "水果", "苹果", "西瓜",
                    "草莓", "香蕉", "葡萄", "蔬菜", "蛋糕", "面包", "甜品", "冰淇淋",
                    "奶茶", "咖啡", "茶", "啤酒", "红酒", "白酒", "饮料", "牛奶",
                    "爆米花", "外卖", "热狗", "奶茶杯", "咖啡杯", "便当", "盒饭",
                    "快餐", "小吃", "米线", "米粉", "煎饼", "自助餐", "饭菜", "面食",
                    "烤肉"],
            "服饰": ["连衣裙", "裙", "衬衫", "卫衣", "外套", "夹克", "风衣", "羽绒服",
                    "毛衣", "针织衫", "西装", "校服", "旗袍", "汉服", "牛仔裤", "短裤",
                    "运动服", "睡衣", "鞋", "运动鞋", "高跟鞋", "靴子", "袜子", "包包",
                    "双肩包", "手提包", "帽子", "围巾", "手套", "墨镜", "眼镜", "手表",
                    "项链", "耳环", "戒指", "首饰", "化妆品", "口红", "裤", "靴",
                    "上衣", "打底衫", "书包", "箱包", "拖鞋", "背包", "旅行箱",
                    "服装", "礼服"],
            "家居": ["沙发", "床", "枕头", "被子", "桌子", "椅子", "凳子", "柜子",
                    "书架", "台灯", "吊灯", "灯具", "窗帘", "地毯", "挂画", "水杯",
                    "杯子", "碗", "筷子", "餐具", "锅", "厨房", "卫生间", "卧室",
                    "客厅", "阳台", "冰箱", "洗衣机", "空调", "电视", "微波炉",
                    "毛巾", "牙刷", "抱枕", "摆件", "装饰画", "墙纸", "桌椅", "收纳",
                    "地板砖", "地砖", "窗户", "吸顶灯", "栏杆", "桌布", "地垫",
                    "相框", "室内效果图", "室内一角"],
            "数码": ["电脑", "笔记本电脑", "台式机", "手机", "平板电脑", "耳机",
                    "键盘", "鼠标", "显示器", "路由器", "相机", "摄像机", "镜头",
                    "游戏机", "手柄", "智能手表", "音箱", "麦克风", "充电器", "数据线",
                    "电路板", "机器人", "无人机", "打印机", "充电宝", "移动电源",
                    "投影仪", "显卡", "硬盘", "数码相框"],
            "文档": ["文字", "文档", "纸张", "书页", "书本", "课本", "作业", "试卷",
                    "笔记", "手写", "表格", "图表", "报告", "合同", "信件", "明信片",
                    "邮票", "海报", "广告", "名片", "二维码", "条形码", "截图",
                    "屏幕截图", "聊天截图", "网页截图", "订单", "发票", "收据", "小票",
                    "门票", "车票", "机票", "登机牌", "身份证", "银行卡", "驾驶证",
                    "护照", "学生证", "毕业证", "学位证", "快递单", "说明书",
                    "题目", "考卷", "板书", "黑板", "幻灯片", "电子表格", "清单",
                    "通知", "公告", "屏幕", "标签", "包装袋", "剪片", "邮折",
                    "地图", "设计效果图", "图纸"],
            "娱乐": ["动漫", "动画", "漫画", "卡通", "插画", "头像", "壁纸", "表情包",
                    "剧照", "电影", "电视剧", "综艺", "游戏", "电竞", "手办",
                    "玩具", "积木", "毛绒玩具", "娃娃", "拼图", "乐高", "吉他", "钢琴",
                    "小提琴", "乐器", "乐谱", "玩偶", "桌游", "麻将", "扑克"],
            # 她这一批照片里最多的就是翻拍的书画作品，接口给的「工笔画/软木画/竹帘画」
            # 一个都不在旧表里，全掉进「待确认」—— 单独开一类，别混进家居的装饰画。
            "艺术": ["绘画", "画作", "图画", "工笔画", "写意画", "国画", "油画",
                     "水彩画", "水墨画", "年画", "壁画", "素描", "版画", "钢笔画",
                     "软木画", "竹帘画", "影雕", "字画", "艺术画", "书法", "字帖",
                     "雕塑", "碑刻", "篆刻", "工艺品", "手工艺品", "陶艺", "剪纸",
                     "刺绣"],
            "活动": ["婚礼", "生日", "派对", "毕业典礼", "聚会", "旅游", "旅行", "度假",
                    "会议", "展览", "比赛", "跑步", "健身", "瑜伽", "篮球", "足球",
                    "羽毛球", "乒乓球", "游泳", "滑雪", "滑板", "骑行", "登山", "操场",
                    "健身房", "春节", "圣诞", "元旦", "烟花", "灯笼", "聚餐", "团建",
                    "生日会", "纪念日", "运动会", "开幕式", "露营", "野餐", "迪士尼",
                    "游乐园", "动物园", "水族馆", "马拉松", "毕业", "攀岩", "潜水",
                    "冲浪", "中秋", "国庆", "万圣节", "闭幕式", "击剑", "台球", "飞盘",
                    "排球",
                    # 她这批里有一堆会场/演出的翻拍：接口给的是「演讲台、单口相声、
                    # 才艺展示」这类词，不写进去就全掉进「待确认」
                    "演唱会", "演出", "演唱", "相声", "歌手", "演讲台", "讲台",
                    "会议桌", "才艺展示"],
            "视频": ["视频", "屏幕录制", "录屏"]
        }

        # 关键词一个都没命中时，用接口给的官方上层标签兜底（root 形如「动物-哺乳动物」）。
        # 先拿二级查（更具体），再拿一级查；查不到才算证据为零。
        # 这一批全是照搬她那份「待确认清单」里真出现过的 root，不是猜的。
        self.root_map = {
            "穿戴": "服饰", "电脑办公": "数码", "家具": "家居", "五金": "家居",
            "家用电器": "家居", "美妆": "服饰",
            "哺乳动物": "动物", "猫": "动物", "狗": "动物", "鸟": "动物",
            "宠物": "动物", "鱼": "动物", "昆虫": "动物",
            "植物": "植物", "花卉": "植物",
            "菜品": "美食", "食物": "美食", "饮料": "美食", "烟酒": "美食",
            "水果": "美食", "生鲜": "美食",
            "人物": "人像", "人物特写": "人像", "公众人物": "人像",
            "交通工具": "交通", "汽车": "交通",
            "建筑": "建筑", "城市": "建筑", "场所": "建筑",
            "自然": "风景", "风景": "风景", "场景": "风景",
            "动漫": "娱乐", "游戏": "娱乐", "玩具": "娱乐", "娱乐": "娱乐",
            "钱币": "文档", "证件": "文档", "票据": "文档", "邮票": "文档",
            "数码": "数码", "电子设备": "数码", "办公文具": "文档", "书籍": "文档",
            # 她这一批里最缺的几族：书画作品、室内/家装、规划图与告示、体育集会
            "绘画": "艺术", "艺术画": "艺术", "工艺品": "艺术", "雕塑": "艺术",
            "书法": "艺术",
            "室内": "家居", "家装建材": "家居", "家居用品": "家居",
            "家居家装": "家居", "家装软饰": "家居", "灯具": "家居",
            "生活用品": "家居", "容器": "家居",
            "箱包": "服饰", "礼品箱包": "服饰",
            "地图": "文档", "设计效果图": "文档", "文字图": "文档",
            "图像素材": "文档", "屏幕截图": "文档", "本册/便签": "文档",
            "彩色动漫": "娱乐", "乐器": "娱乐",
            "体育活动": "活动", "典礼活动": "活动", "会议学习活动": "活动",
            "体育用品": "活动",
            "冰雪": "风景", "山峦": "风景", "数码产品": "数码",
            "服装": "服饰", "窗帘": "家居", "厨具/餐具": "家居",
            # 一级标签兜底：「动物-其他」「自然风景-湖泊」这类二级没列出来的也能接住
            "动物": "动物", "自然风景": "风景", "人物活动": "活动",
        }

        # 家居/数码/服饰经常只是和主体同框：一张猫照接口第 1 名就是背景里的「沙发」，
        # 照单全收会把照片归到家居。这三类的证据平时打折，只有整屏再没别的主角时才作数。
        self.scene_cats = ("家居", "数码", "服饰")

        self.settings = self.load_settings()
        saved_dir = self.settings.get("watch_dir")
        # 上次记的文件夹可能已经被删了（或者是我测试时写进去的临时目录），
        # 那样界面会显示一个不存在的路径，点开始只说「没有照片」，很莫名。
        self.watch_dir = saved_dir if saved_dir and os.path.isdir(saved_dir) else self.desktop_dir()
        self.target_dir = os.path.join(self.desktop_dir(), self.REPO_NAME)
        # 仓库固定在桌面，扫描时必须排除它，否则会把刚分好的文件再当新文件处理一遍
        self.repo_name = self.REPO_NAME
        self.processed_files = set()
        self.monitor_wake = threading.Event()   # 点了停止就叫醒监控线程，不用等满一轮
        self.new_count = self.dup_count = self.fail_count = self.review_count = 0
        self.shrunk_count = 0
        self.repo_index = None
        self._ui_queue = queue.Queue()
        # 只有「压小了几张」是工作线程自己记的账，其余计数都在这条主线上改
        self._state_lock = threading.Lock()
        self.job_running = False
        self.stop_requested = False
        self.monitoring = False

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(80, self.drain_ui)

    # ---------- 界面 ----------

    def pick_font(self):
        families = {f.lower() for f in tkfont.families(root=self.root)}
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Segoe UI"):
            if name.lower() in families:
                return name
        return "TkDefaultFont"

    def font(self, size=10, weight=""):
        return (self.font_name, size, weight) if weight else (self.font_name, size)

    def card(self, parent, pady=10):
        """白底加 1px 描边的小面板，用来把「选范围 / 开始 / 日志」三段分开。"""
        return tk.Frame(parent, bg=CARD, padx=14, pady=pady,
                        highlightbackground=LINE, highlightthickness=1)

    def button(self, parent, text, command, bg=CARD, fg=TEXT, hover=None, width=None,
               height=None, bold=False, size=10):
        btn = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                        font=self.font(size, "bold" if bold else ""), relief=tk.FLAT, bd=0,
                        width=width, height=height, cursor="hand2", highlightthickness=0,
                        activebackground=hover or bg, activeforeground=fg)
        btn.base_bg, btn.hover_bg = bg, hover or bg
        btn.bind("<Enter>", lambda e: btn.config(bg=btn.hover_bg) if self.is_on(btn) else None)
        btn.bind("<Leave>", lambda e: btn.config(bg=btn.base_bg) if self.is_on(btn) else None)
        return btn

    @staticmethod
    def is_on(btn):
        return str(btn["state"]) == tk.NORMAL

    def soft_button(self, parent, text, command, width=None, size=10):
        return self.button(parent, text, command, bg="#F1F5F9", fg=ACCENT,
                           hover="#E2E8F0", width=width, size=size)

    def apply_styles(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Sort.Horizontal.TProgressbar", troughcolor="#E5EAF1",
                        background=ACCENT, bordercolor=LINE, lightcolor=ACCENT,
                        darkcolor=ACCENT, thickness=10)

    def check(self, parent, text, var):
        """Tk 原生那个小方框在高分屏下只画得出半个边，看着像坏了。改成整块底色当开关，
        前面带 ✓/○，勾没勾一眼就分明。"""
        btn = tk.Checkbutton(parent, text=text, variable=var, indicatoron=False,
                             bg="#F1F5F9", selectcolor="#DBEAFE", fg=TEXT,
                             activebackground="#E2E8F0", activeforeground=TEXT,
                             font=self.font(9), relief=tk.FLAT, bd=0,
                             highlightthickness=0, padx=12, pady=6, cursor="hand2")

        def mark(*_):
            btn.config(text=("✓ " if var.get() else "○ ") + text)

        var.trace_add("write", mark)
        mark()
        return btn

    def fit_window(self):
        """字号用的是「点」，同一套界面在高分屏上会整体长高一截。写死 780 高会把日志
        挤得只剩一条，所以按内容真实请求定尺寸，再夹到屏幕范围内。"""
        self.root.update_idletasks()
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        width = max(900, min(self.root.winfo_reqwidth() + 24, screen_w - 60))
        height = max(620, min(self.root.winfo_reqheight() + 16, screen_h - 90))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(min(760, width), min(520, height))

    def _build_ui(self):
        self.apply_styles()

        head = self.card(self.root, pady=12)
        head.pack(fill=tk.X)
        title_row = tk.Frame(head, bg=CARD)
        title_row.pack(fill=tk.X)
        tk.Label(title_row, text="📷 AI 照片整理助手", font=self.font(17, "bold"),
                 bg=CARD, fg=TEXT).pack(side=tk.LEFT)
        tk.Label(title_row, text=f"v{VERSION}", font=self.font(9), bg="#EDF2F7", fg=MUTED,
                 padx=7, pady=1).pack(side=tk.LEFT, padx=(9, 0), pady=(4, 0))
        tk.Label(title_row, text="照片直接搬进仓库，原地不留副本", font=self.font(9), bg=CARD, fg=MUTED,
                 anchor="e").pack(side=tk.RIGHT, pady=(6, 0))
        tk.Label(head, text="选一个放照片的文件夹，或者直接收桌面上散着的图片",
                 font=self.font(10), bg=CARD, fg=MUTED, anchor="w").pack(fill=tk.X, pady=(6, 0))

        self.status_label = tk.Label(self.root, text="状态：还没开始", font=self.font(10, "bold"),
                                     anchor="w", padx=12, pady=7)
        self.status_label.pack(fill=tk.X, pady=(12, 8))
        self.paint_status("状态：还没开始", "idle")

        scope = self.card(self.root)
        scope.pack(fill=tk.X, pady=(0, 8))
        tk.Label(scope, text="整理范围", font=self.font(9, "bold"), bg=CARD, fg=MUTED,
                 anchor="w").pack(fill=tk.X)

        path_row = tk.Frame(scope, bg=CARD)
        path_row.pack(fill=tk.X, pady=(6, 2))
        self.watch_var = tk.StringVar(value=self.watch_dir)
        self.btn_choose = self.soft_button(path_row, "📁 换文件夹", self.choose_folder, width=12)
        self.btn_choose.pack(side=tk.RIGHT, padx=(8, 0))
        self.path_box = tk.Entry(path_row, textvariable=self.watch_var, state="readonly",
                                 font=self.font(10), bg="#F8FAFC", fg=TEXT, readonlybackground="#F8FAFC",
                                 relief=tk.FLAT, highlightbackground=LINE, highlightcolor=ACCENT,
                                 highlightthickness=1)
        self.path_box.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=5)
        self.show_folder(self.watch_dir)

        quick_row = tk.Frame(scope, bg=CARD)
        quick_row.pack(fill=tk.X, pady=(8, 4))
        self.btn_desktop = self.button(quick_row, "🖥 整理桌面", self.sort_desktop,
                                       bg=ACCENT, fg="white", hover=ACCENT_HOVER,
                                       width=13, bold=True)
        self.btn_desktop.pack(side=tk.LEFT)
        tk.Label(quick_row, text="只看桌面这一层，不钻进子文件夹",
                 font=self.font(9), bg=CARD, fg=MUTED).pack(side=tk.LEFT, padx=(9, 0))

        opt_row = tk.Frame(scope, bg=CARD)
        opt_row.pack(fill=tk.X, pady=(6, 0))
        self.sub_var = tk.BooleanVar(value=bool(self.settings.get("include_sub", False)))
        self.monitor_var = tk.BooleanVar(value=bool(self.settings.get("keep_monitoring", False)))
        self.check(opt_row, "包括子文件夹", self.sub_var).pack(side=tk.LEFT)
        self.check(opt_row, "整理完继续监控（新存的自动归类）", self.monitor_var).pack(side=tk.RIGHT)

        act = self.card(self.root)
        act.pack(fill=tk.X, pady=(0, 8))
        btn_row = tk.Frame(act, bg=CARD)
        btn_row.pack(fill=tk.X)
        self.btn_stop = self.button(btn_row, "⏹ 停止", self.stop_everything, bg=GREY_BTN,
                                    fg="#64748B", width=10, height=1)
        self.btn_stop.config(state=tk.DISABLED)
        self.btn_stop.pack(side=tk.RIGHT, padx=(8, 0))
        self.btn_open = self.soft_button(btn_row, "📂 打开结果", self.open_repo, width=12)
        self.btn_open.pack(side=tk.RIGHT, padx=(8, 0))
        self.btn_start = self.button(btn_row, "▶ 开始整理", self.start_job, bg=GREEN,
                                     fg="white", hover=GREEN_HOVER, height=2, bold=True, size=13)
        self.btn_start.pack(side=tk.LEFT, fill=tk.X, expand=True)

        bar_row = tk.Frame(act, bg=CARD)
        bar_row.pack(fill=tk.X, pady=(10, 0))
        self.progress = ttk.Progressbar(bar_row, mode="determinate", maximum=100, value=0,
                                        style="Sort.Horizontal.TProgressbar")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress_label = tk.Label(bar_row, text="已处理 0 / 0", font=self.font(9),
                                       bg=CARD, fg=MUTED, width=13, anchor="e")
        self.progress_label.pack(side=tk.RIGHT, padx=(8, 0))

        log_card = self.card(self.root, pady=8)
        log_card.pack(fill=tk.BOTH, expand=True)
        head_row = tk.Frame(log_card, bg=CARD)
        head_row.pack(fill=tk.X)
        tk.Label(head_row, text="整理日志", font=self.font(9, "bold"), bg=CARD, fg=MUTED).pack(side=tk.LEFT)
        tk.Label(head_row, text="结果在 桌面\\" + self.REPO_NAME, font=self.font(9),
                 bg=CARD, fg=MUTED).pack(side=tk.RIGHT)
        self.log_area = scrolledtext.ScrolledText(
            log_card, font=self.font(10), state="disabled", height=6, width=1,
            bg="#FBFCFE", fg=TEXT,
            relief=tk.FLAT, insertbackground=TEXT, highlightbackground=LINE,
            highlightcolor=ACCENT, highlightthickness=1, wrap=tk.WORD, padx=8, pady=6,
            spacing1=2, spacing3=2)
        self.log_area.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        for tag, color in (("ok", GREEN), ("warn", "#B45309"), ("error", RED), ("dim", MUTED)):
            self.log_area.tag_configure(tag, foreground=color)

        self.fit_window()

    def show_folder(self, path):
        """路径框就一格宽，开头的 C:\\Users\\... 没有信息量，滚到末尾让她看见文件夹名。"""
        self.watch_dir = path
        self.watch_var.set(path)
        self.path_box.xview_moveto(1.0)

    def sort_desktop(self):
        """桌面的语义就是「摊在外面的那些文件」：永远只看顶层，不进子文件夹。
        桌面上常挂着整个项目或游戏整合包，递归会一口气吞进几千个不相干的文件。"""
        self.show_folder(self.desktop_dir())
        self.save_settings()
        self.start_job(source="desktop")

    def choose_folder(self):
        initial = self.watch_dir if os.path.isdir(self.watch_dir) else self.desktop_dir()
        path = filedialog.askdirectory(title="选择要整理的照片文件夹", initialdir=initial)
        if not path:
            return
        self.show_folder(os.path.normpath(path))
        self.save_settings()
        self.log(f"待整理文件夹：{self.watch_dir}")

    def open_repo(self):
        if not os.path.isdir(self.target_dir):
            messagebox.showinfo("还没有整理结果",
                                "仓库文件夹还没生成。\n先点「开始整理」，结束后这里就能看到分类结果。")
            return
        try:
            os.startfile(self.target_dir)
        except OSError as e:
            self.log(f"打不开整理结果文件夹：{e}")

    # ---------- 设置 ----------

    def settings_path(self):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, SETTINGS_DIR, "settings.json")

    def load_settings(self):
        try:
            with open(self.settings_path(), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_settings(self):
        payload = {"watch_dir": self.watch_dir,
                   "include_sub": bool(self.sub_var.get()),
                   "keep_monitoring": bool(self.monitor_var.get())}
        try:
            path = self.settings_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except OSError as e:
            self.log(f"设置没能保存：{e}")

    @staticmethod
    def desktop_dir():
        """OneDrive 接管桌面时 ~/Desktop 并不是真桌面，注册表里才有准地址。"""
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
            path = os.path.expandvars(str(value))
            if os.path.isdir(path):
                return path
        except (OSError, ValueError):
            pass
        return os.path.join(os.path.expanduser("~"), "Desktop")

    def key_file_candidates(self):
        # 打包时 spec 把 key.txt 一起塞进了 exe（_MEIPASS），等于密钥随 exe 外泄；
        # 而且只查 _MEIPASS 会让「把 key.txt 放在 exe 旁边」完全不起作用。
        # 所以优先用 exe 同级目录，_MEIPASS 只作为旧行为的兜底。
        dirs = []
        if getattr(sys, "frozen", False):
            dirs.append(os.path.dirname(sys.executable))
        dirs.append(os.path.dirname(os.path.abspath(__file__)))
        if hasattr(sys, "_MEIPASS"):
            dirs.append(sys._MEIPASS)
        dirs.append(os.getcwd())
        seen = set()
        for d in dirs:
            if d and d.lower() not in seen:
                seen.add(d.lower())
                yield os.path.join(d, "key.txt")

    def load_keys(self):
        key_file = next((p for p in self.key_file_candidates() if os.path.exists(p)), None)

        if key_file is not None:
            with open(key_file, 'r', encoding='utf-8') as f:
                lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
            if len(lines) >= 3:
                self.app_id, self.api_key, self.secret_key = lines[0], lines[1], lines[2]
                return True
            # 只报行数和文件位置，绝不把密钥打进日志或弹窗
            messagebox.showerror(
                "错误",
                f"授权文件格式不对：{key_file}\n"
                f"需要连续 3 行非空内容：app_id / api_key / secret_key\n"
                f"当前有效行数：{len(lines)}"
            )
        else:
            messagebox.showerror("错误", "缺少授权文件 key.txt！\n请把它放在 AI.exe 同一个目录下。")
        self.root.destroy()
        return False

    # 监控线程里直接操作 tkinter 控件会偶发卡死（连 root.after 从子线程调都不安全，
    # 主线程没进 mainloop 时会 RuntimeError: main thread is not in main loop）。
    # 所以线程只往队列丢消息，控件一律由主线程的 drain_ui 来改。
    def log(self, message):
        self._ui_queue.put(("log", message))

    def paint_status(self, text, tone):
        bg, fg = TONES.get(tone, TONES["idle"])
        self.status_label.config(text=text, bg=bg, fg=fg)

    def log_tag(self, message):
        if message.startswith(("✅", "♻️", "📄")):
            return "ok"
        if message.startswith(("⚠️", "🔍")) or "没能" in message:
            return "warn"
        if message.startswith("接口错误") or "错误 [" in message:
            return "error"
        return "dim" if message.startswith("🔎") else ""

    def append_log(self, message):
        self.log_area.config(state='normal')
        tag = self.log_tag(message)
        self.log_area.insert(tk.END, message + "\n", tag or ())
        self.log_area.see(tk.END)
        self.log_area.config(state='disabled')

    def drain_ui(self):
        try:
            while True:
                item = self._ui_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self.append_log(item[1])
                elif kind == "progress":
                    self.report_progress(item[1], item[2])
                elif kind == "job_done":
                    self.finish_job(item[1])
                elif kind == "monitor_off":
                    self.monitor_stopped()
                elif kind == "fatal":
                    self.handle_fatal(item[1], item[2])
        except queue.Empty:
            pass
        self.root.after(80, self.drain_ui)

    def report_progress(self, done, total):
        self.progress.config(maximum=max(total, 1), value=done)
        self.progress_label.config(text=f"已处理 {done} / {total}")
        if not self.stop_requested:     # 收尾那几张的进度别把「正在停止」盖掉
            self.paint_status(f"状态：正在整理（{done}/{total}）", "run")

    def set_running_ui(self, running):
        for btn in (self.btn_start, self.btn_desktop, self.btn_choose):
            btn.config(state=tk.DISABLED if running else tk.NORMAL)
        self.btn_stop.config(state=tk.NORMAL if running else tk.DISABLED,
                             bg=RED if running else GREY_BTN,
                             fg="white" if running else "#64748B")

    # ---------- 一键整理 ----------

    def collect_files(self, source="folder", exts=None):
        """列出待整理的照片和视频，仓库自己和临时文件一定跳过。"""
        exts = exts or self.IMAGE_EXT + self.VIDEO_EXT
        found = []
        base = self.desktop_dir() if source == "desktop" else self.watch_dir
        deep = source != "desktop" and self.sub_var.get()
        if not os.path.isdir(base):
            return found
        if deep:
            for dir_path, dir_names, file_names in os.walk(base):
                dir_names[:] = [d for d in dir_names if not self.is_excluded_name(d)
                                and not self.inside_repo(os.path.join(dir_path, d))]
                for name in sorted(file_names):
                    path = os.path.join(dir_path, name)
                    if self.is_candidate(name, path, exts):
                        found.append(path)
        else:
            for name in sorted(os.listdir(base)):
                path = os.path.join(base, name)
                if self.is_candidate(name, path, exts):
                    found.append(path)
        return found

    def count_lookalikes(self, source):
        """返回「12 个 .heic、3 个 .webp」这样的串，没找到就返回空。"""
        counts = {}
        for path in self.collect_files(source, self.LOOKALIKE_EXT):
            ext = os.path.splitext(path)[1].lower()
            counts[ext] = counts.get(ext, 0) + 1
        return "、".join(f"{n} 个 {ext}" for ext, n in
                        sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def empty_folder_text(self, base, others, source):
        if source == "desktop":
            tail = "桌面这一层只收摊在外面的图片。照片在某个文件夹里的话，" \
                   "用「📁 换文件夹」选中那个文件夹再点开始。"
        else:
            tail = "照片要是放在子文件夹里，勾上「包括子文件夹」再点开始。"
        lines = [f"这里没找到可以整理的图片或视频：\n{base}",
                 "支持 jpg / jpeg / png / mp4 / mov。"]
        if others:
            lines.append(f"另外这里还有 {others}：这些是 iPhone 或网页图片的格式，本程序读不了。\n"
                         "iPhone 上打开「设置 → 相机 → 格式」选「兼容性最好」，之后拍的就直接是 jpg；"
                         "已经拍好的在电脑上用「照片」App 另存为 jpg 也能整理。")
        lines.append(tail)
        return "\n\n".join(lines)

    def is_excluded_name(self, name):
        return name == self.repo_name or name.startswith(('.', '~', '$'))

    def is_candidate(self, name, path, exts=None):
        exts = exts or self.IMAGE_EXT + self.VIDEO_EXT
        return (not self.is_excluded_name(name)
                and name.lower().endswith(exts)
                and os.path.isfile(path) and not self.inside_repo(path))

    def inside_repo(self, path):
        # 用 realpath：经快捷链接、映射盘符绕进仓库的也要认出来
        target = os.path.normcase(os.path.realpath(path))
        repo = os.path.normcase(os.path.realpath(self.target_dir))
        return target == repo or target.startswith(repo + os.sep)

    def list_names(self):
        try:
            return set(os.listdir(self.watch_dir))
        except OSError:
            return set()

    def start_job(self, source="folder"):
        if self.job_running or self.monitoring:
            return
        self.names_before_job = self.list_names()    # 要赶在 collect_files 之前，中间才没有空当
        files = self.collect_files(source)
        base = self.desktop_dir() if source == "desktop" else self.watch_dir
        keep_monitoring = self.monitor_var.get()
        self.save_settings()
        if not files:
            title = "桌面上没有要整理的图片" if source == "desktop" else "这里没有可整理的照片"
            messagebox.showinfo(title, self.empty_folder_text(
                base, self.count_lookalikes(source), source))
            return
        self.job_running = True
        self.stop_requested = False
        # 接着监控时以「开工前就在的」为准：整理那几分钟里新存进来的，监控要接手
        self.processed_files = self.names_before_job
        self.new_count = self.dup_count = self.fail_count = self.review_count = 0
        self.shrunk_count = 0
        self.repo_index = None      # 仓库她可能自己动过，每轮重新数一遍
        self.set_running_ui(True)
        self.progress.config(maximum=len(files), value=0)
        self.progress_label.config(text=f"已处理 0 / {len(files)}")
        where = "桌面" if source == "desktop" else os.path.basename(base.rstrip("\\/")) or base
        self.paint_status(f"状态：正在整理 {where} 的 {len(files)} 个文件", "run")
        self.log(f"开始整理：{base}（{len(files)} 个文件，搬走不复制）")
        threading.Thread(target=self.job_loop, args=(files, keep_monitoring), daemon=True).start()

    def job_loop(self, files, keep_monitoring):
        total = len(files)
        # 三路一起问之前先把仓库数一遍。这步不能省：她那批老照片里几百张早就整理过了，
        # 索引没建好就开问，一轮下来当天那点免费额度就烧光了。
        if self.repo_index is None:
            self.repo_index = self.build_repo_index()
        left = deque()          # (路径, 未来的结果)，按提交顺序排好，落盘也按这个顺序
        done = 0
        offline = 0             # 连着几张都连不上网

        def settle(path, future):
            """收一张问完的照片：搬进仓库、记一笔进度。返回 False 表示整批都该停了。"""
            nonlocal done, offline
            done += 1
            try:
                plan = future.result()
                if plan is None:
                    self.process_file(path)      # 仓库里已有这张，收尾一次接口都不发
                else:
                    self.commit(path, *plan)
                offline = 0
            except Exception as e:
                if isinstance(e, ApiError) and e.fatal:
                    # 配额用完 / 密钥失效，继续跑下去只会同一件事报几百次错
                    self._ui_queue.put(("fatal", str(e), e.help))
                    return False
                # 剩下的一律只算这一张的账：文件坏了、或者接口就是不肯看这一张
                self.fail_count += 1
                self.log(f"⚠️ {os.path.basename(path)} 没能整理：{e}")
                offline = offline + 1 if is_network_error(e) else 0
                if offline >= self.NETWORK_FAIL_LIMIT:
                    self._ui_queue.put(("fatal", f"连着 {offline} 张都连不上接口", NETWORK_HELP))
                    return False
            self._ui_queue.put(("progress", done, total))
            return True

        def flush(everything=False):
            while left and (everything or len(left) >= self.API_WORKERS * 2):
                if not settle(*left.popleft()):
                    for _, task in left:
                        task.cancel()    # 整批都停了，排队里还没开问的别再花次数
                    return False
            return True

        # 问一次接口要在网上等一秒多，一张一张问的话几百张全耗在等回音上，所以三张一起问。
        # 但工作线程只管读图和问接口，搬文件、计数器、写清单仍旧按提交顺序回到这条线上 ——
        # 共享状态自始至终只有一个线程在改，进度条也不会跳着走。
        with ThreadPoolExecutor(max_workers=self.API_WORKERS,
                                thread_name_prefix="ask") as pool:
            for path in files:
                if self.stop_requested:
                    break
                left.append((path, pool.submit(self.probe, path)))
                if not flush():
                    return
            if not flush(True):        # 按了停止也要把已经问完的那几张收干净
                return
        if self.stop_requested:
            self.log(f"已停止，还有 {total - done} 个没整理。")
        self._ui_queue.put(("job_done", keep_monitoring and not self.stop_requested))

    def job_summary(self):
        parts = [f"新增 {self.new_count} 个"]
        if self.review_count:
            parts.append(f"{self.review_count} 个待确认")
        if self.dup_count:
            parts.append(f"仓库里已有 {self.dup_count} 个")
        if self.shrunk_count:
            parts.append(f"{self.shrunk_count} 张大图压小后才发的接口")
        if self.fail_count:
            parts.append(f"没能整理 {self.fail_count} 个")
        return "，".join(parts)

    def finish_job(self, keep_monitoring, ok=True):
        self.job_running = False
        self.set_running_ui(False)
        if keep_monitoring and not self.stop_requested:
            self.start_monitoring()
        elif ok:
            stopped = self.stop_requested
            verb = "已停止" if stopped else "整理完成"
            self.paint_status(f"状态：{verb}（{self.job_summary()}）", "warn" if stopped else "ok")
            self.log(f"{'⚠️' if stopped else '✅'} {verb}：{self.job_summary()}。"
                     f"结果在 {self.target_dir}")
            if self.review_count:
                self.log(f"🔍 不太确定的都放在「待确认」，接口原话记在 "
                         f"{os.path.join(self.target_dir, self.REVIEW_NOTE)}，"
                         f"把这个文件发给我就能照着补词表，不用重跑。")

    def handle_fatal(self, message, help_text):
        self.monitoring = False
        self.finish_job(False, ok=False)
        self.log(f"⚠️ 中途停下了（{message}）：{self.job_summary()}。没整理的都还在原地。")
        self.paint_status("状态：已停止（接口返回错误）", "error")
        messagebox.showwarning("接口出错了", message if not help_text else f"{message}\n\n{help_text}")

    # ---------- 持续监控 ----------

    def start_monitoring(self):
        if not os.path.isdir(self.watch_dir):
            self.log(f"监控没能启动：{self.watch_dir} 不存在")
            return
        self.monitoring = True
        self.monitor_wake.clear()
        self.stop_requested = False
        self.set_running_ui(True)
        self.paint_status("状态：正在监控这个文件夹，新存进来的会自动归类", "ok")
        self.log(f"👀 已开始监控：{self.watch_dir}")
        threading.Thread(target=self.monitor_loop, daemon=True).start()

    def monitor_stopped(self):
        self.monitoring = False
        self.job_running = False
        self.set_running_ui(False)
        self.paint_status("状态：监控已停止", "idle")

    def stop_everything(self):
        """只负责打招呼，「开始」要等后台线程真的收完尾（job_done / monitor_off）才放开。
        立刻放开的话，她马上再点一次开始，就会有两条线程同时搬同一批照片。"""
        if not (self.job_running or self.monitoring):
            return
        self.stop_requested = True
        self.monitoring = False
        self.monitor_wake.set()
        self.btn_stop.config(state=tk.DISABLED, bg=GREY_BTN, fg="#64748B")
        self.paint_status("状态：正在停止，等手上这几张收尾…", "warn")

    def on_close(self):
        """跑着的时候直接点 X，进程立刻就没了，她下次打开完全不知道这轮断在哪儿。"""
        if not (self.job_running or self.monitoring):
            self.root.destroy()
            return
        what = "整理还在进行" if self.job_running else "监控还开着"
        if not messagebox.askyesno(
                "确定要关闭吗",
                f"{what}，现在关就中断了。\n"
                "已经整理好的照片已经搬进仓库了，还没弄的仍在原地，下次接着整理会自动跳过弄好的，"
                "不会重复花接口次数。\n\n"
                "确定停止并关闭吗？"):
            return
        self.stop_requested = True
        self.monitoring = False
        self.root.destroy()

    def monitor_loop(self):
        waiting = {}            # 名字 -> 上一轮看到的 (大小, 修改时间)
        while True:
            self.monitor_wake.wait(self.POLL_SECONDS)
            if not self.monitoring:
                break
            try:
                current_files = set(os.listdir(self.watch_dir))
            except OSError as e:
                self.log(f"监控目录读不到了：{e}")
                break
            # 已经搬走的名字要忘掉，不然下次再存一张同名的就永远没人理
            self.processed_files &= current_files
            for name in sorted(current_files - self.processed_files):
                if not self.monitoring:
                    break
                path = os.path.join(self.watch_dir, name)
                if not self.is_candidate(name, path):
                    self.processed_files.add(name)
                    continue
                stamp = self.file_stamp(path)
                if stamp is None or waiting.get(name) != stamp:
                    waiting[name] = stamp        # 还在写（下载、拷贝到一半），下一轮再看
                    continue
                waiting.pop(name)
                self.processed_files.add(name)
                self.log(f"发现新文件：{name}")
                try:
                    self.process_file(path)
                except Exception as e:
                    if isinstance(e, ApiError) and e.fatal:
                        self._ui_queue.put(("fatal", str(e), e.help))
                        return
                    self.fail_count += 1
                    self.log(f"⚠️ {name} 没能整理：{e}")
                if not os.path.exists(path):
                    self.processed_files.discard(name)   # 搬走了，同名的下一张算新文件
        self._ui_queue.put(("monitor_off",))

    @staticmethod
    def file_stamp(path):
        """(大小, 修改时间)，连着两轮一样才算存完了。空文件、被别的程序锁着的都返回 None。"""
        try:
            with open(path, "rb"):
                st = os.stat(path)
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns) if st.st_size else None

    def file_year_month(self, file_path):
        """拍摄时间优先取 EXIF，拿不到就用文件修改时间；月份一定补零。"""
        try:
            with Image.open(file_path) as img:
                exif = img._getexif() or {}
            raw = exif.get(36867) or exif.get(36868) or exif.get(306)
            if isinstance(raw, bytes):
                raw = raw.decode('utf-8', 'ignore')
            if raw:
                year, month = str(raw)[:4], str(raw)[5:7]
                if year.isdigit() and month.isdigit() and 1 <= int(month) <= 12:
                    return year, f"{int(month):02d}"
        except Exception:
            pass
        dt = datetime.fromtimestamp(os.path.getmtime(file_path))
        return str(dt.year), dt.strftime('%m')

    def api_items(self, img_data):
        """调 advancedGeneral，只返回带 keyword 的条目。接口报错一律抛异常，
        不能当成「没识别出来」。
        官方文档：本接口最多返回 5 条，且没有 top_num 这个参数（实测传 1/3/8/10 一样），
        唯一可用的选项是 baike_num。"""
        for attempt in range(len(self.RETRY_WAITS) + 1):
            result = self.client.advancedGeneral(img_data)
            if not isinstance(result, dict):
                raise RuntimeError(f"接口返回格式异常: {type(result).__name__}")
            if "error_code" not in result:
                return [r for r in (result.get('result') or [])
                        if isinstance(r, dict) and r.get('keyword')]
            error = ApiError(result["error_code"], result.get("error_msg", ""))
            if error.code != self.QPS_CODE or attempt == len(self.RETRY_WAITS):
                raise error
            # 错误码 18 只是问得太快，不是额度用光：歇一会儿同一张再问一次就行。
            # 三路并发容易撞在一起，所以每路再错开一点随机时间，别卡同一秒重试。
            self.backoff(attempt)

    def backoff(self, attempt):
        # 乘一个随机倍数：三路一起撞上限时，别三家卡在同一秒回头再问一遍
        wait = self.RETRY_WAITS[attempt] * (1.0 + random.random())
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and not self.stop_requested:
            time.sleep(0.05)

    def read_for_api(self, path):
        """只决定「发多大的一份字节给接口」，仓库里搬走的仍然是原图。
        相机原图十几 MB，base64 一编码就超了 4 MB 上限，接口一张都不收。"""
        with open(path, "rb") as f:
            data = f.read()
        if len(data) <= self.SEND_MAX_BYTES and not self.too_wide(data):
            return data
        with self._state_lock:          # 三路并发都会走到这儿，裸 += 会漏记
            self.shrunk_count += 1
        return self.shrink(data)

    def too_wide(self, data):
        """全景图、长截图字节不大，长边却可能超过接口的像素上限，一样会被退回来。"""
        try:
            with Image.open(io.BytesIO(data)) as img:
                return max(img.size) > self.API_MAX_SIDE
        except Exception:
            return False                    # 打不开就原样发，让接口自己表态

    def shrink(self, data):
        """缩到长边 1024 再降质量，够归类用了；压不动也照样发一次，让接口自己表态。"""
        try:
            img = Image.open(io.BytesIO(data))
            img.thumbnail((self.SEND_MAX_SIDE, self.SEND_MAX_SIDE))
            img = img.convert("RGB")
            buf = io.BytesIO()
            for quality in (85, 70, 55, 40):
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality)
                if buf.tell() <= self.SEND_MAX_BYTES:
                    break
            return buf.getvalue()
        except Exception:
            return data                     # 打不开就原样发，错误自有上面一层处理

    def local_hint(self, path):
        """不花接口额度就能定下来的两类：文件名里写着截图，或者像素特征就是截屏。
        手机相册里这类特别多，白拿的判断就别去烧当天那点免费次数。"""
        name = os.path.basename(path).lower()
        if any(word in name for word in self.SCREENSHOT_WORDS):
            return "文档", "屏幕截图", "文件名里写着「截图」"
        return self.screenshot_by_pixels(path)

    def screenshot_by_pixels(self, path):
        """截屏的特征同时满足才算：png、没有 EXIF、缩略图颜色极少、有一个占掉三成画面的
        纯色底（白底页面或黑底界面），再加对边是一条纯色栏（状态栏/导航栏/网页留白）。
        真照片带 EXIF、颜色也杂；宁可漏判也不要把她拍的照片归进文档。"""
        if not path.lower().endswith(".png"):
            return None
        try:
            with Image.open(path) as img:
                width, height = img.size
                if width < 240 or height < 240:
                    return None
                try:
                    if img.getexif():
                        return None
                except Exception:
                    pass
                thumb = img.convert("RGB").resize(
                    (96, max(2, int(96 * height / width))))
                colors = thumb.getcolors(maxcolors=self.MAX_SHOT_COLORS)
                if colors is None:
                    return None
                biggest = max(count for count, _ in colors)
                flat = biggest >= thumb.size[0] * thumb.size[1] * 0.3
                flat = flat and self.edges_are_flat(thumb)
        except Exception:
            return None
        if not flat:
            return None
        return "文档", "屏幕截图", "png、无 EXIF、颜色极少、对边是纯色栏"

    @staticmethod
    def edges_are_flat(thumb):
        """截图上下（或左右）通常一整条同色，照片边缘总会有内容。"""
        width, height = thumb.size
        step_x = max(1, width // 24)
        step_y = max(1, height // 24)
        rows = ([thumb.getpixel((x, 0)) for x in range(0, width, step_x)],
                [thumb.getpixel((x, height - 1)) for x in range(0, width, step_x)],
                [thumb.getpixel((0, y)) for y in range(0, height, step_y)],
                [thumb.getpixel((width - 1, y)) for y in range(0, height, step_y)])
        uniform = [len(set(row)) <= 2 for row in rows]
        return (uniform[0] and uniform[1]) or (uniform[2] and uniform[3])

    def classify_image(self, img_data):
        return self.decide(self.api_items(img_data))[:2]

    def classify_verbose(self, img_data):
        return self.decide(self.api_items(img_data))

    def decide(self, items):
        """返回 (大类, 目录名, 依据)。依据给日志和待确认清单看；
        证据太薄就不硬归，宁可让她一眼看见「待确认」。"""
        dump = self.describe(items)
        evidence = self.evidence_of(items)
        if not evidence:
            return self.REVIEW_CAT, self.REVIEW_LEAF, dump or "接口没返回结果"
        ranked = sorted(evidence.items(), key=lambda kv: -kv[1][0])
        cat, cell = ranked[0]
        total, leaf = cell[0], cell[1]
        if total < self.LOW_EVIDENCE:
            return self.REVIEW_CAT, self.REVIEW_LEAF, dump
        if len(ranked) > 1 and ranked[1][1][0] >= total * self.AMBIGUOUS_RATIO:
            self.log(f"🔎 {cat} 和 {ranked[1][0]} 证据接近：{dump}")
        return cat, leaf, ""

    @staticmethod
    def score_of(item):
        score = item.get("score")
        return float(score) if isinstance(score, (int, float)) and score >= 0 else 0.0

    def evidence_of(self, items):
        """把五条结果按大类累加。同一类有几个词互相印证就比单条高分更可信：
        猫照里「英国短毛猫 + 小狗 + 短毛家猫」加起来压过一条背景「沙发」。
        关键词映射不上才用官方 root，root 说的只是「大致哪一族」，证据要打折。"""
        evidence = {}
        for item in items:
            keyword = str(item.get("keyword") or "")
            # 只有接口真的没给 score 才兜底。0 分就是零分：清单里第五条经常是个 0.00 的废词，
            # 用 or 兜底就等于给废词发一张 0.10 的入场券，够它跟真正的线索一样响。
            raw = item.get("score")
            score = self.NO_SCORE_FLOOR if raw is None else self.score_of(item)
            hit = self.match_category(keyword)
            if hit:
                cat, term, strength = hit
                weight = score * self.STRENGTH_WEIGHT[strength - 1]
            else:
                root_hit = self.match_root(item.get("root"))
                if not root_hit:
                    continue
                cat, term = root_hit
                weight = score * self.ROOT_WEIGHT
            cell = evidence.setdefault(cat, [0.0, term, -1.0])
            cell[0] += weight
            if weight > cell[2]:        # 目录名跟着最强那条证据走
                cell[1], cell[2] = term, weight
        # 家居·数码·服饰常常只是主体的背景，得打折。但满屏都是家具的室内照根本没有
        # 别的主角，再打一次折就跌破「证据不足」线，白白扔进待确认。所以只有照片
        # 确实有个站得住的主体时，这三类才降级成背景。
        subject = max((cell[0] for cat, cell in evidence.items()
                       if cat not in self.scene_cats), default=0.0)
        if subject >= self.LOW_EVIDENCE:
            for cat, cell in evidence.items():
                if cat in self.scene_cats:
                    cell[0] *= self.SCENE_PENALTY
        return evidence

    def describe(self, items):
        """接口原话的一行摘要，写进待确认清单就能照着补词表，不必再花额度试。"""
        return "、".join(
            "{}{:.2f}{}".format(i.get("keyword"), self.score_of(i),
                                "(" + i["root"] + ")" if i.get("root") else "")
            for i in items[:5])

    def match_root(self, root):
        """root 形如「动物-哺乳动物」；先按二级查，再按一级查。"""
        if not root:
            return None
        head, sep, tail = str(root).partition('-')
        for label in ((tail, head) if sep else (head,)):
            cat = self.root_map.get(label)
            if cat:
                return cat, label
        return None

    def match_category(self, keyword):
        """接口的词比配置表细得多（英国短毛猫、微信支付截图），只做全等匹配会全部掉进
        「待确认」。中文复合名词的中心语在后，所以按三档强度算：
        3 完全一样（精确词优先，专门用来盖掉 heuristic），2 词在末尾（短毛猫算猫），
        1 只在中间出现（「宠物食品」里的宠物只是修饰，不能算宠物）。
        单字词只认末尾，不然「水果」会带着水字把照片抓进风景。
        返回 (大类, 目录名, 强度)；目录名用配置表里的词，不然每张照片都长一个新文件夹。"""
        best = None
        for broad_cat, terms in self.category_map.items():
            for term in terms:
                if keyword == term:
                    strength = 3
                elif keyword.endswith(term):
                    strength = 2
                elif len(term) >= 2 and term in keyword:
                    strength = 1
                else:
                    continue
                cand = (strength, len(term), broad_cat, term)
                if best is None or cand > best:
                    best = cand
        return (best[2], best[3], best[0]) if best else None

    @staticmethod
    def file_key(path):
        """判重用的三元组：文件名 + 大小 + 修改时间。以前复制时 copy2 会保留 mtime，
        所以老版本留在桌面上的那一份和仓库里的 key 天然相同，一找一个准。"""
        st = os.stat(path)
        return os.path.basename(path).lower(), st.st_size, int(st.st_mtime)

    def build_repo_index(self):
        """先把仓库整个数一遍，已经整理过的直接跳过，一次接口都不发。
        不这么做的话，她每点一次「开始整理」，几百张老照片就把当天免费额度烧光了。
        记下路径是为了判重时能翻出仓库里那一份来逐字节比对。"""
        index = {}
        for dir_path, _, file_names in os.walk(self.target_dir):
            for name in file_names:
                path = os.path.join(dir_path, name)
                try:
                    index.setdefault(self.file_key(path), path)
                except OSError:
                    pass
        return index

    def already_in_repo(self, file_path):
        """仓库里已经有这一张了。逐字节确认过是真的一样，才敢把原地这份删掉 ——
        上一版是复制，她桌面和仓库里各留了一份，这轮得替她收干净。"""
        if self.repo_index is None:
            self.repo_index = self.build_repo_index()
        twin = self.repo_index.get(self.file_key(file_path))
        if twin is None:
            return False
        self.dup_count += 1
        name = os.path.basename(file_path)
        try:
            same = os.path.samefile(file_path, twin)
        except OSError:
            same = False
        if same:
            # 换了条路径指到仓库里那一份自己：「逐字节一样」是当然的，删了就真没了
            self.log(f"⚠️ {name} 就是仓库里的那一份，没动它")
            return True
        if not self.identical(file_path, twin):
            self.log(f"⚠️ {name} 和仓库里那张同名同大小，内容却不是同一份，留在原地没动")
            return True
        try:
            os.remove(file_path)
            self.log(f"♻️ {name} 仓库里已有同一张，原地那份重复的删掉了")
        except OSError as e:
            self.log(f"⚠️ {name} 仓库里已有同一张，可原地这份删不掉：{e.strerror}")
        return True

    @staticmethod
    def identical(a, b):
        """逐字节比一遍才敢当重复删掉。不能用 filecmp.cmp：它带结果缓存，
        同名、同大小、同 mtime 的两份会直接沿用上一轮的结论 —— 而那正是判重的场景。"""
        try:
            with open(a, "rb") as fa, open(b, "rb") as fb:
                while True:
                    block_a, block_b = fa.read(1 << 20), fb.read(1 << 20)
                    if block_a != block_b:
                        return False
                    if not block_a:
                        return True
        except OSError:
            return False

    def move_to_repo(self, src, dest):
        """像资源管理器里拖过去一样搬走，原地不留副本。
        同一个盘直接改名：这一步是原子的，中途关掉程序既不会有半张照片，也不会丢照片。
        跨盘（U 盘、移动硬盘）改名做不到，那就先复制到 .part，核对字节数一致才敢动原件。"""
        try:
            os.replace(src, dest)
            return
        except OSError:
            pass                                  # 换盘符了，只能复制完再删
        tmp = dest + ".part"
        try:
            shutil.copy2(src, tmp)
            if os.path.getsize(tmp) != os.path.getsize(src):
                raise OSError("搬过去的大小和原件对不上，原件没有动")
            os.replace(tmp, dest)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise
        try:
            os.remove(src)
        except OSError as e:
            # 仓库里那份已经妥了，只是原地那份没权限删（只读、被别的程序占着）
            self.log(f"⚠️ {os.path.basename(src)} 已在仓库里，但原来那份删不掉：{e.strerror}")

    def note_review(self, filename, evidence):
        """把拿不准的图和接口原话记进仓库里的清单：她把那个 txt 发过来，
        我照着补词表就行，不用再花额度重跑一遍。"""
        try:
            os.makedirs(self.target_dir, exist_ok=True)
            with open(os.path.join(self.target_dir, self.REVIEW_NOTE), "a",
                      encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M}  {filename}  →  {evidence}\n")
        except OSError as e:
            self.log(f"待确认清单没能写入：{e}")

    def probe(self, file_path):
        """读图 + 问接口，是最慢的一步，所以放在工作线程里跑。
        返回 None 表示仓库里已经有这张了，一次接口都不用问。"""
        if self.repo_index and self.file_key(file_path) in self.repo_index:
            return None
        filename = os.path.basename(file_path)
        if filename.lower().endswith(self.VIDEO_EXT):
            return "视频", "动态影像", ""
        hint = self.local_hint(file_path)
        if hint:
            return hint
        return self.classify_verbose(self.read_for_api(file_path))

    def process_file(self, file_path):
        plan = self.probe(file_path)
        if plan is None:
            self.already_in_repo(file_path)     # 判重收尾：删原地那份、记一笔，不发接口
            return
        self.commit(file_path, *plan)

    def commit(self, file_path, broad_category, top_keyword, note):
        """搬文件、记这笔账。只在这条主线线程上跑。"""
        filename = os.path.basename(file_path)
        if self.already_in_repo(file_path):
            return                          # 排队期间同名的另一张刚落进仓库

        year, month = self.file_year_month(file_path)

        dest_folder = os.path.join(self.target_dir, f"{year}年", f"{month}月", broad_category, top_keyword)
        os.makedirs(dest_folder, exist_ok=True)

        dest_path = os.path.join(dest_folder, filename)
        base_name, ext = os.path.splitext(filename)
        counter = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(dest_folder, f"{base_name}_{counter}{ext}")
            counter += 1

        self.move_to_repo(file_path, dest_path)
        self.repo_index.setdefault(self.file_key(dest_path), dest_path)
        self.new_count += 1
        if broad_category == self.REVIEW_CAT:
            self.review_count += 1
            self.note_review(filename, note)
            self.log(f"🔍 {filename} 拿不准，先放「待确认」，"
                     f"原话记在 {self.REVIEW_NOTE}")
        elif note:
            self.log(f"📄 {filename} 没花接口次数（{note}）"
                     f" -> {year}年/{month}月/{broad_category}/{top_keyword}")
        else:
            self.log(f"✅ 自动归类: {filename} -> {year}年/{month}月/"
                     f"{broad_category}/{top_keyword}")


def enable_hidpi():
    """笔记本多是 125%/150% 缩放，不声明 DPI 感知的话 Windows 会把整个窗口拉糊。"""
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


if __name__ == "__main__":
    enable_hidpi()
    root = tk.Tk()
    app = AutoMonitorApp(root)
    root.mainloop()