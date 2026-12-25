"""抖音请求签名层（vendored）。

来源与许可归属见技能根目录的 PROVENANCE.md。本模块与下列同级文件共同构成签名层：

- ``sm3``            : 纯 Python SM3（a_bogus 的哈希底座）
- ``aBogus``         : a_bogus 载荷构造与编码
- ``websign``        : x-secsdk-web-signature（受保护接口的二次签名）
- ``params``         : 签名器抽象基类
- ``douyin_params``  : 抖音实现，对外只暴露 ``DouYinParams``

只改过 douyin_params.py 的一处 import（上游依赖其项目内的 custom 常量，
此处改为本模块内定义），签名算法本身逐字节保留上游实现。
"""

from douyin_params import USERAGENT, DouYinParams

__all__ = ["USERAGENT", "DouYinParams"]
