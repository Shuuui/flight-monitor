"""中国常见机场/城市三字码到中文名映射。

各爬虫与配置共享同一份映射表，避免在多个文件里各自维护不一致的字典。
"""

CITY_NAMES = {
    "PEK": "北京",
    "PKX": "北京",
    "BJS": "北京",
    "SHA": "上海",
    "PVG": "上海",
    "CAN": "广州",
    "SZX": "深圳",
    "CTU": "成都",
    "TFU": "成都",
    "CKG": "重庆",
    "XIY": "西安",
    "KMG": "昆明",
    "HGH": "杭州",
    "NKG": "南京",
    "WUH": "武汉",
    "CSX": "长沙",
    "XMN": "厦门",
    "TAO": "青岛",
    "TSN": "天津",
    "CGO": "郑州",
    "SYX": "三亚",
    "HAK": "海口",
    "LZO": "泸州",
    "HRB": "哈尔滨",
    "SHE": "沈阳",
    "DLC": "大连",
    "FOC": "福州",
    "NNG": "南宁",
    "KWE": "贵阳",
    "LHW": "兰州",
    "URC": "乌鲁木齐",
    "TNA": "济南",
    "HFE": "合肥",
    "NGB": "宁波",
    "WNZ": "温州",
    "ZUH": "珠海",
    "CGQ": "长春",
    "LJG": "丽江",
    "DLU": "大理",
    "JHG": "西双版纳",
    "DIG": "香格里拉",
    "TCZ": "腾冲",
    "SJW": "石家庄",
    "TYN": "太原",
    "HET": "呼和浩特",
    "KHN": "南昌",
    "YNT": "烟台",
    "XNN": "西宁",
    "INC": "银川",
    "LXA": "拉萨",
    "KWL": "桂林",
    "SWA": "揭阳",
    "WUX": "无锡",
    "JJN": "泉州",
    "MIG": "绵阳",
    "NAO": "南充",
    "YBP": "宜宾",
    "ZHA": "湛江",
    "BHY": "北海",
    "DYG": "张家界",
}


def resolve_city_name(code: str, explicit_name: str = "") -> str:
    """根据三字码解析中文城市名。

    优先采用配置里显式填写的中文名；若未填或与三字码相同，则查公共映射表，
    最后兜底返回原始三字码。
    """
    raw_code = (code or "").strip()
    upper_code = raw_code.upper()
    name = (explicit_name or "").strip()
    if name and name.upper() != upper_code:
        return name
    return CITY_NAMES.get(upper_code, name or raw_code)
