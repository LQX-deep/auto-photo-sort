"""离线测试用的桩：不联网、不读真实密钥，替掉百度接口和真实图片。"""

from PIL import Image

EXIF_DATETIME_ORIGINAL = 36867


def make_image(path, api_dt=None, size=(200, 100)):
    """api_dt 传字符串则写入 EXIF DateTimeOriginal，否则只有文件时间。"""
    img = Image.new("RGB", size)
    if api_dt is not None:
        exif = img.getexif()
        exif[EXIF_DATETIME_ORIGINAL] = api_dt
        img.save(path, exif=exif)
    else:
        img.save(path)


class StubClient:
    """替掉 AipImageClassify：原样返回预设的 payload（bytes/数字/字典都行），
    payload 是异常实例就抛出，并记下每次调用收到的字节长度和参数。"""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def advancedGeneral(self, image, options=None):
        self.calls.append((len(image), options))
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload
