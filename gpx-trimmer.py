# SPDX-License-Identifier: Apache-2.0
#
# Copyright 2026 YKIM
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# [법적 제한 안내 / Legal notice]
# 1. 보증 없음: 이 소프트웨어는 "있는 그대로(AS IS)" 제공되며, 정확성·안정성·특정 목적 적합성을
#    보증하지 않습니다. 저작권자는 사용으로 인한 사고·부상·데이터 손실·기타 손해에 대해 책임지지 않습니다.
# 2. 안전: GPS 위치·거리·지도 정보에는 오차가 있을 수 있습니다. 등산·길찾기·안전 판단의 유일한
#    근거로 사용하지 말고, 지도·나침반·현지 안내 등 다른 수단을 함께 사용하세요.

import bisect
import copy
import datetime
import io
import json
import math
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import console
import dialogs
import ui
from objc_util import ObjCClass, ObjCInstance, on_main_thread

try:  # Pythonista에 기본 포함 — 커넥션 재사용(keep-alive)으로 타일 다운로드가 빨라짐
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:  # pragma: no cover
    requests = None


CACHE_DIR = os.path.expanduser("~/Documents/.esri_tile_cache")
USER_AGENT = "GPX-Trimmer/1.2 (Pythonista)"

# ---- 설정 파일: trekker.py 와 같은 trek_config.json 을 공유한다 ({"vworld_key": "..."})
try:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
except NameError:
    SCRIPT_DIR = os.path.expanduser("~/Documents")
CONFIG_PATH = os.path.join(SCRIPT_DIR, "trek_config.json")
CONFIG_FALLBACKS = [
    os.path.join(os.path.expanduser("~/Documents"), "treks", "trek_config.json"),
    os.path.join(os.getcwd(), "trek_config.json"),
    os.path.join(os.path.expanduser("~/Documents"), "trek_config.json"),
]
_VWORLD_NAMES = ("vworld_key", "vworldkey", "vworld", "vworld_api_key", "vworld_apikey")


def load_config():
    seen = set()
    for path in [CONFIG_PATH] + CONFIG_FALLBACKS:
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        try:
            with open(path, "r", encoding="utf-8-sig") as f:  # 메모장 등이 붙이는 BOM 허용
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def clean_key(text):
    """키 앞뒤 공백·따옴표·줄바꿈 제거"""
    return "".join(str(text or "").split()).strip("\"'\u201c\u201d\u2018\u2019")


def find_vworld_key(cfg):
    for k, v in cfg.items():
        if str(k).strip().lower().replace("-", "_") in _VWORLD_NAMES:
            return clean_key(v)
    return ""


CONFIG = load_config()
VWORLD_KEY = find_vworld_key(CONFIG)


def save_vworld_key(key):
    """VWorld 키를 trek_config.json 에 저장 (다른 설정 항목은 보존). 앱을 다시 실행하지 않아도 바로 적용."""
    global VWORLD_KEY
    key = clean_key(key)
    base = dict(CONFIG)
    for k in list(base):
        if str(k).strip().lower().replace("-", "_") in _VWORLD_NAMES:
            del base[k]
    base["vworld_key"] = key
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(base, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    CONFIG.clear()
    CONFIG.update(base)
    VWORLD_KEY = key


# ---- 지도 종류
DEFAULT_LAYER = "esri"
LAYERS = OrderedDict([
    ("esri", {"name": "Esri (위성)", "ext": "jpg", "maxz": 19, "attrib": "© Esri"}),
    ("opentopo", {"name": "Topo", "ext": "png", "maxz": 17, "attrib": "© OpenTopoMap, OSM"}),
    ("cyclosm", {"name": "CyclOSM (등산)", "ext": "png", "maxz": 19, "attrib": "© CyclOSM, OSM"}),
    ("vworld_base", {"name": "국토부 (일반)", "ext": "png", "maxz": 19, "attrib": "© VWorld"}),
    ("vworld_sat", {"name": "국토부 (위성)", "ext": "jpeg", "maxz": 19, "attrib": "© VWorld"}),
])


def tile_remote_url(layer, z, x, y):
    if layer == "esri":
        return ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                f"World_Imagery/MapServer/tile/{z}/{y}/{x}")
    if layer == "opentopo":
        return f"https://tile.opentopomap.org/{z}/{x}/{y}.png"
    if layer == "cyclosm":
        return f"https://{'abc'[(x + y) % 3]}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png"
    if layer == "vworld_base" and VWORLD_KEY:
        return f"https://api.vworld.kr/req/wmts/1.0.0/{VWORLD_KEY}/Base/{z}/{y}/{x}.png"
    if layer == "vworld_sat" and VWORLD_KEY:
        return f"https://api.vworld.kr/req/wmts/1.0.0/{VWORLD_KEY}/Satellite/{z}/{y}/{x}.jpeg"
    return None


def is_valid_tile(data):
    """온전한 PNG/JPEG 인지 확인 (키 오류 안내문(XML/JSON)이나 잘린 응답을 걸러냄)"""
    if not data or len(data) < 64:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data[-12:-8] == b"\x00\x00\x00\x00" and data[-8:-4] == b"IEND"
    if data[:2] == b"\xff\xd8":
        return data[-2:] == b"\xff\xd9"
    return False


# ---------------------------------------------------------------------------
# 계산 / GPX 입출력
# ---------------------------------------------------------------------------

def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (
        math.sin(dp / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def build_prefix_distances_km(points):
    """포인트별 누적 거리(km) 배열을 한 번만 미리 계산"""
    if not points:
        return []
    prefix = [0.0] * len(points)
    total = 0.0
    for i in range(1, len(points)):
        lat1, lon1 = points[i - 1]["lat"], points[i - 1]["lon"]
        lat2, lon2 = points[i]["lat"], points[i]["lon"]
        if lat1 is not None and lon1 is not None and lat2 is not None and lon2 is not None:
            total += haversine_km(lat1, lon1, lat2, lon2)
        prefix[i] = total
    return prefix


def strip_ns(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


# 지도 보기 상태: 연속 줌 레벨(zf) + 정규화 메르카토르 중심(cx, cy)
ZF_MIN, ZF_MAX = 2.0, 19.0
DEFAULT_VIEW = (36.3, 127.8, 6.6)   # 경로가 없을 때 처음 보이는 곳 (위도, 경도, 줌): 한반도 전체


def latlon_to_norm(lat, lon):
    """WGS84 -> 정규화 Web Mercator (0..1)"""
    lat = max(-85.05112878, min(85.05112878, lat))
    x = (lon + 180.0) / 360.0
    sin_lat = math.sin(math.radians(lat))
    y = 0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)
    return x, y


def norm_to_latlon(x, y):
    lon = x * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y))))
    return lat, lon


def simplify_rdp(points, eps):
    """Ramer-Douglas-Peucker 선 단순화 (손으로 그린 선의 떨림/중복 포인트 제거)"""
    n = len(points)
    if n < 3:
        return list(points)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    e2 = eps * eps
    while stack:
        a, b = stack.pop()
        ax, ay = points[a]
        bx, by = points[b]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            px, py = points[i]
            if seg2 == 0:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
                d2 = (px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2
            if d2 > best:
                best, bi = d2, i
        if best > e2 and bi > 0:
            keep[bi] = True
            stack.append((a, bi))
            stack.append((bi, b))
    return [p for p, k in zip(points, keep) if k]


def make_drawn_gpx(strokes, name="Drawn Track"):
    """손으로 그린 선들([(lat, lon) 또는 (lat, lon, 고도), ...] 목록)을 parse_gpx 결과와 같은 구조로 만든다.
    여러 번 그은 선은 그은 순서대로 하나의 트랙으로 이어진다."""
    ns = "http://www.topografix.com/GPX/1.1"
    ET.register_namespace("", ns)
    root = ET.Element(f"{{{ns}}}gpx", {"version": "1.1"})
    points = []
    for stroke in strokes:
        for p in stroke:
            ele = p[2] if len(p) > 2 else None
            pt = make_point(ns, "trkpt", p[0], p[1], ele, new="draw")
            pt["index"] = len(points)
            points.append(pt)
    prefix = build_prefix_distances_km(points)
    return {
        "tree": ET.ElementTree(root),
        "root": root,
        "ns": ns,
        "mode": "trkpt",
        "points": points,
        "prefix_dist_km": prefix,
        "gaps": detect_gaps(points, prefix),
        "trk_name": name,
        "source_path": "",
        "drawn": True,
    }


def detect_gaps(points, prefix):
    """연속한 두 포인트가 비정상적으로 멀리 떨어진 곳(= 끊긴 곳)을 [(i, i+1), ...] 로 찾는다.
    기준: 평소 포인트 간격(중앙값)의 12배 또는 30 m 중 큰 값보다 멀리 뛴 곳"""
    n = len(points)
    if n < 3 or not prefix:
        return []
    steps = [(prefix[i + 1] - prefix[i]) * 1000.0 for i in range(n - 1)]
    nz = sorted(x for x in steps if x > 0.05)
    med = nz[len(nz) // 2] if nz else 0.0
    thr = max(30.0, 12.0 * med)
    return [(i, i + 1) for i, x in enumerate(steps) if x > thr]


def resample_path(latlon, step_m=8.0, max_pts=6000):
    """[(lat, lon), ...] 선을 약 step_m 미터 간격으로 촘촘하게 나눈다 (양 끝점 포함).
    손으로 그린 선이 듬성듬성하면 '끊긴 곳'으로 오인되고 GPX 품질도 떨어지므로 보간해 준다."""
    if len(latlon) < 2:
        return list(latlon)
    seg = [
        haversine_km(latlon[i][0], latlon[i][1], latlon[i + 1][0], latlon[i + 1][1]) * 1000.0
        for i in range(len(latlon) - 1)
    ]
    total = sum(seg)
    if total <= 0:
        return [latlon[0], latlon[-1]]
    step = max(step_m, total / max_pts)
    out = [latlon[0]]
    next_d = step
    walked = 0.0
    for i, d in enumerate(seg):
        while next_d < walked + d and d > 0:
            f = (next_d - walked) / d
            out.append((
                latlon[i][0] + (latlon[i + 1][0] - latlon[i][0]) * f,
                latlon[i][1] + (latlon[i + 1][1] - latlon[i][1]) * f,
            ))
            next_d += step
        walked += d
    if haversine_km(out[-1][0], out[-1][1], latlon[-1][0], latlon[-1][1]) * 1000.0 > step * 0.3:
        out.append(latlon[-1])
    else:
        out[-1] = latlon[-1]
    return out


def make_point(ns, mode, lat, lon, ele=None, time_text="", new=None):
    """GPX 포인트 dict (parse_gpx 의 points 항목과 같은 구조)를 새로 만든다"""
    tag = "rtept" if mode == "rtept" else "trkpt"
    elem = ET.Element(f"{{{ns}}}{tag}", {"lat": f"{lat:.7f}", "lon": f"{lon:.7f}"})
    ele_text = ""
    if ele is not None:
        ele_text = f"{ele:.1f}"
        ET.SubElement(elem, f"{{{ns}}}ele").text = ele_text
    if time_text:
        ET.SubElement(elem, f"{{{ns}}}time").text = time_text
    # new: "draw"(그리기) / "join"(이어 그리기) = 아직 지형 고도를 적용하지 않은 새 구간 (지도에서 그릴 때의 색으로 표시)
    return {"index": 0, "elem": elem, "lat": lat, "lon": lon, "time": time_text, "ele": ele_text, "new": new}


def parse_gpx_from_bytes(raw_bytes, source_path=""):
    root = ET.fromstring(raw_bytes)
    tree = ET.ElementTree(root)

    ns_match = re.match(r"^\{(.+?)\}", root.tag)
    default_ns = ns_match.group(1) if ns_match else "http://www.topografix.com/GPX/1/1"
    ET.register_namespace("", default_ns)

    points = []
    trkpts = root.findall(f".//{{{default_ns}}}trkpt")
    mode = "trkpt"
    if not trkpts:
        trkpts = root.findall(".//trkpt")
    if not trkpts:
        trkpts = root.findall(f".//{{{default_ns}}}rtept") or root.findall(".//rtept")
        mode = "rtept"

    for idx, elem in enumerate(trkpts):
        lat = float(elem.attrib["lat"]) if "lat" in elem.attrib else None
        lon = float(elem.attrib["lon"]) if "lon" in elem.attrib else None
        time_text = ""
        ele_text = ""
        for child in elem:
            cname = strip_ns(child.tag)
            if cname == "time" and child.text:
                time_text = child.text.strip()
            elif cname == "ele" and child.text:
                ele_text = child.text.strip()
        points.append({
            "index": idx,
            "elem": elem,
            "lat": lat,
            "lon": lon,
            "time": time_text,
            "ele": ele_text,
        })

    trk_name_elem = root.find(f".//{{{default_ns}}}trk/{{{default_ns}}}name")
    if trk_name_elem is None:
        trk_name_elem = root.find(".//trk/name")
    trk_name = (trk_name_elem.text or "").strip() if trk_name_elem is not None else ""

    prefix_dist_km = build_prefix_distances_km(points)

    return {
        "gaps": detect_gaps(points, prefix_dist_km),
        "tree": tree,
        "root": root,
        "ns": default_ns,
        "mode": mode,
        "points": points,
        "prefix_dist_km": prefix_dist_km,
        "trk_name": trk_name,
        "source_path": source_path,
    }


def parse_gpx(filepath):
    with open(filepath, "rb") as f:
        raw_bytes = f.read()
    return parse_gpx_from_bytes(raw_bytes, source_path=filepath)


# --- 역방향 저장용 시간 처리 -------------------------------------------------

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?$"
)


def _parse_iso(text):
    """ISO8601 문자열 -> (naive datetime, 소수 자릿수, tz 접미사). 실패 시 None"""
    m = _ISO_RE.match((text or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7) or ""
    micro = int(frac[:6].ljust(6, "0")) if frac else 0
    try:
        dt = datetime.datetime(y, mo, d, h, mi, s, micro)
    except ValueError:
        return None
    return dt, len(frac), (m.group(8) or "")


def _format_iso(dt, frac_len, tz):
    out = dt.strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond and frac_len < 6:  # 뒤집은 결과에 소수 초가 생기면 잃지 않도록 자릿수 확보
        frac_len = max(frac_len, 3 if dt.microsecond % 1000 == 0 else 6)
    if frac_len:
        out += "." + f"{dt.microsecond:06d}"[: min(frac_len, 6)].ljust(frac_len, "0")
    return out + tz


def _find_child(elem, name):
    for child in elem:
        if strip_ns(child.tag) == name:
            return child
    return None


def _mirror_times(elems):
    """원래 순서의 포인트 요소들의 시간 간격을 거울처럼 뒤집는다.

    뒤집은 뒤에도 시간이 증가 순서를 유지하도록
    new_t = t_first + (t_last - t) 로 바꾼다 (시작 시각과 각 구간의 소요 시간은 보존).
    시간이 일부 포인트에만 있거나 해석할 수 없으면 <time>을 모두 제거해
    시간 순서가 뒤섞인 GPX가 만들어지지 않게 한다.
    """
    time_els = [_find_child(e, "time") for e in elems]
    if all(t is None for t in time_els):
        return

    parsed = []
    ok = all(t is not None and t.text for t in time_els)
    if ok:
        parsed = [_parse_iso(t.text) for t in time_els]
        ok = all(parsed)

    if not ok:
        for e, t in zip(elems, time_els):
            if t is not None:
                e.remove(t)
        return

    t_first = parsed[0][0]
    t_last = parsed[-1][0]
    for t_el, (dt, frac_len, tz) in zip(time_els, parsed):
        t_el.text = _format_iso(t_first + (t_last - dt), frac_len, tz)


def save_trimmed_gpx(gpx_data, start_idx, end_idx, out_path, new_name="", reverse=False):
    points = gpx_data["points"]
    if not points:
        raise ValueError("잘라낼 GPX 포인트가 없습니다.")
    if start_idx < 0 or end_idx >= len(points) or start_idx > end_idx:
        raise ValueError("시작/끝 인덱스 범위가 올바르지 않습니다.")

    # 원본 트리를 건드리지 않도록 복사본을 사용 (매 저장마다 파일을 다시 파싱할 필요가 없음)
    selected = [copy.deepcopy(p["elem"]) for p in points[start_idx : end_idx + 1]]
    if reverse:
        _mirror_times(selected)
        selected.reverse()

    ns = gpx_data["ns"]
    mode = gpx_data["mode"]

    new_root = ET.Element(f"{{{ns}}}gpx", {
        "version": gpx_data["root"].attrib.get("version", "1.1"),
        "creator": "Pythonista GPX Trimmer",
    })

    meta = ET.SubElement(new_root, f"{{{ns}}}metadata")
    meta_name = ET.SubElement(meta, f"{{{ns}}}name")
    meta_name.text = new_name or os.path.splitext(os.path.basename(out_path))[0]

    if mode == "trkpt":
        trk = ET.SubElement(new_root, f"{{{ns}}}trk")
        name_el = ET.SubElement(trk, f"{{{ns}}}name")
        name_el.text = new_name or (gpx_data["trk_name"] or "Trimmed Track")
        trkseg = ET.SubElement(trk, f"{{{ns}}}trkseg")
        for elem in selected:
            trkseg.append(elem)
    else:
        rte = ET.SubElement(new_root, f"{{{ns}}}rte")
        name_el = ET.SubElement(rte, f"{{{ns}}}name")
        name_el.text = new_name or (gpx_data["trk_name"] or "Trimmed Route")
        for elem in selected:
            rte.append(elem)

    new_tree = ET.ElementTree(new_root)
    try:
        ET.indent(new_tree, space="  ")
    except AttributeError:
        pass
    new_tree.write(out_path, encoding="utf-8", xml_declaration=True)


# ---------------------------------------------------------------------------
# 지형 고도 (DEM) 조회: 그린 경로의 포인트에 고도를 채우는 데 사용
# ---------------------------------------------------------------------------

ELEV_ZOOM = 14   # Terrarium 타일 줌 (한 픽셀 약 8m; 원본 DEM 해상도 30m 안팎이라 충분)
TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"


class ElevationError(Exception):
    pass


def _http_bytes(url, timeout=8):
    if requests is not None:
        resp = requests.get(url, timeout=(4, timeout), headers={"User-Agent": USER_AGENT})
        if resp.status_code != 200:
            raise ElevationError(f"HTTP {resp.status_code}")
        return resp.content
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class ElevationSampler:
    """AWS Terrarium DEM 타일(PNG, 고도 = R*256 + G + B/256 - 32768 m)에서 고도를 읽는다.

    - 필요한 타일을 한꺼번에 병렬로 받아 오고, 디스크에 캐시해 두 번째부터는 오프라인에서도 동작
    - 4개 픽셀을 거리에 비례해 섞는 쌍선형 보간 (타일 경계도 자연스럽게 이어짐)
    """

    def __init__(self, zoom=ELEV_ZOOM, fetch=None):
        self.z = zoom
        self._fetch = fetch or self._fetch_tile
        self._tiles = {}   # (tx, ty) -> (Image, PixelAccess)

    def _cache_path(self, x, y):
        return os.path.join(CACHE_DIR, "terrarium", str(self.z), str(x), f"{y}.png")

    def _fetch_tile(self, x, y):
        path = self._cache_path(x, y)
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    data = f.read()
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    return data
            except OSError:
                pass
        data = _http_bytes(TERRARIUM_URL.format(z=self.z, x=x, y=y))
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise ElevationError("타일 형식 오류")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except OSError:
            pass
        return data

    def _world_px(self, lat, lon):
        nx, ny = latlon_to_norm(lat, lon)
        n = (2 ** self.z) * 256.0
        return nx * n - 0.5, ny * n - 0.5   # 픽셀 중심 기준 좌표

    def _needed(self, latlons):
        lim = (2 ** self.z) * 256 - 1
        keys = set()
        for lat, lon in latlons:
            ux, uy = self._world_px(lat, lon)
            x0, y0 = int(math.floor(ux)), int(math.floor(uy))
            for X in (x0, x0 + 1):
                for Y in (y0, y0 + 1):
                    keys.add((max(0, min(lim, X)) >> 8, max(0, min(lim, Y)) >> 8))
        return keys

    def prefetch(self, latlons):
        from PIL import Image   # Pythonista 에 기본 포함
        missing = [k for k in self._needed(latlons) if k not in self._tiles]
        if not missing:
            return
        with ThreadPoolExecutor(max_workers=6) as ex:
            blobs = list(ex.map(lambda k: self._fetch(*k), missing))
        for k, data in zip(missing, blobs):
            im = Image.open(io.BytesIO(data)).convert("RGB")
            self._tiles[k] = (im, im.load())

    def _pixel(self, X, Y):
        lim = (2 ** self.z) * 256 - 1
        X, Y = max(0, min(lim, X)), max(0, min(lim, Y))
        r, g, b = self._tiles[(X >> 8, Y >> 8)][1][X & 255, Y & 255]
        return r * 256.0 + g + b / 256.0 - 32768.0

    def sample(self, lat, lon):
        ux, uy = self._world_px(lat, lon)
        x0, y0 = int(math.floor(ux)), int(math.floor(uy))
        fx, fy = ux - x0, uy - y0
        e00, e10 = self._pixel(x0, y0), self._pixel(x0 + 1, y0)
        e01, e11 = self._pixel(x0, y0 + 1), self._pixel(x0 + 1, y0 + 1)
        top = e00 + (e10 - e00) * fx
        bot = e01 + (e11 - e01) * fx
        return top + (bot - top) * fy


def _open_meteo_elevations(latlons):
    """대체 수단: Open-Meteo 고도 API (한 번에 100점, 너무 많으면 포기)"""
    if len(latlons) > 3000:
        raise ElevationError("포인트가 너무 많아요")
    out = []
    for i in range(0, len(latlons), 100):
        chunk = latlons[i : i + 100]
        url = (
            "https://api.open-meteo.com/v1/elevation?latitude="
            + ",".join(f"{la:.6f}" for la, _ in chunk)
            + "&longitude="
            + ",".join(f"{lo:.6f}" for _, lo in chunk)
        )
        data = _http_json(url, timeout=6)
        vals = data.get("elevation") if isinstance(data, dict) else None
        if not vals or len(vals) != len(chunk):
            raise ElevationError("응답 오류")
        out.extend(float(v) for v in vals)
    return out


def lookup_elevations(latlons, sampler=None):
    """[(lat, lon), ...] 각 지점의 지형 고도(m)와 출처를 (값 목록, 출처) 로 돌려준다.
    Terrarium DEM 타일을 먼저 쓰고, 실패하면 Open-Meteo 로 시도한다. 둘 다 안 되면 ElevationError."""
    if not latlons:
        return [], ""
    try:
        sp = sampler or ElevationSampler()
        sp.prefetch(latlons)
        return [sp.sample(la, lo) for la, lo in latlons], "terrarium"
    except Exception as e1:
        try:
            return _open_meteo_elevations(latlons), "open-meteo"
        except Exception as e2:
            raise ElevationError(f"{e1} / {e2}")


def with_ele(p, ele):
    """포인트 dict 에 고도를 넣은 새 dict (원본 요소는 건드리지 않아 되돌리기가 안전)"""
    elem = copy.deepcopy(p["elem"])
    child = _find_child(elem, "ele")
    if child is None:
        ns = elem.tag.split("}")[0] + "}" if "}" in elem.tag else ""
        child = ET.Element(f"{ns}ele")
        elem.insert(0, child)
    child.text = f"{ele:.1f}"
    return dict(p, elem=elem, ele=f"{ele:.1f}", new=None)   # 고도를 적용했으므로 일반 경로 색으로


@on_main_thread
def present_share_sheet(filepath, anchor_view=None):
    """iOS UIActivityViewController로 파일 앱(iCloud/폰 저장) 및 공유 시트 표시"""
    NSURL = ObjCClass("NSURL")
    NSArray = ObjCClass("NSArray")
    UIActivityViewController = ObjCClass("UIActivityViewController")
    UIApplication = ObjCClass("UIApplication")

    file_url = NSURL.fileURLWithPath_(filepath)
    items = NSArray.arrayWithObject_(file_url)
    activity_vc = UIActivityViewController.alloc().initWithActivityItems_applicationActivities_(
        items, None
    )

    key_window = UIApplication.sharedApplication().keyWindow()
    root_vc = key_window.rootViewController() if key_window else None
    while root_vc and root_vc.presentedViewController():
        root_vc = root_vc.presentedViewController()

    if not root_vc:
        console.open_in(filepath)
        return

    popover = activity_vc.popoverPresentationController()
    if popover is not None:
        if anchor_view is not None:
            objc_view = ObjCInstance(anchor_view)
            popover.setSourceView_(objc_view)
            popover.setSourceRect_(objc_view.bounds())
        else:
            popover.setSourceView_(root_vc.view())

    root_vc.presentViewController_animated_completion_(activity_vc, True, None)


# ---------------------------------------------------------------------------
# 타일 로더 (백그라운드 풀 + 메모리 LRU + 디스크 캐시)
# ---------------------------------------------------------------------------

class TileLoader:
    """타일을 제한된 수의 워커 스레드로 가져온다.

    - 스레드 수 제한 + 요청 우선순위(화면 중앙에 가까운 타일, 저해상도 타일 먼저)
    - requests.Session 으로 TLS 연결 재사용
    - 디스크 캐시 읽기/디코딩도 워커에서 처리해 UI(메인) 스레드를 막지 않음
    - 임시 파일에 쓴 뒤 교체해서 중간에 끊겨도 깨진 캐시가 남지 않음
    - 실패한 타일은 잠시 후에만 재시도
    워커는 UI를 직접 건드리지 않고 version 값만 올린다 (메인 스레드가 폴링).
    """

    MAX_MEM = 300            # 화면이 큰 아이패드에서도 보이는 타일이 밀려나지 않도록
    NUM_WORKERS = 6
    RETRY_SEC = 8.0

    def __init__(self):
        self.version = 0
        self._mem = OrderedDict()
        self._lock = threading.Lock()
        self._pending = {}   # key -> generation
        self._failed = {}    # key -> 실패 시각
        self._queue = queue.PriorityQueue()
        self._seq = 0
        self._gen = 0
        self._session = None
        self._started = False
        self.vworld_error = ""   # VWorld 타일 오류 안내 (키 확인 등)

    # --- 메인 스레드에서 쓰는 API ---
    def peek(self, key):
        with self._lock:
            img = self._mem.get(key)
            if img is not None:
                self._mem.move_to_end(key)
            return img

    def is_failed(self, key):
        return key in self._failed

    def has_failed(self):
        return bool(self._failed)

    def clear_failed(self):
        with self._lock:
            self._failed.clear()

    def pending_count(self):
        with self._lock:
            return len(self._pending)

    def new_generation(self):
        """화면이 바뀌어 더 이상 필요 없는 대기 요청은 워커가 건너뛰게 한다"""
        with self._lock:
            self._gen += 1
            self._pending.clear()

    def request(self, key, priority=50):
        with self._lock:
            if key in self._mem:
                return
            if self._pending.get(key) == self._gen:
                return
            failed_at = self._failed.get(key)
            if failed_at is not None and time.time() - failed_at < self.RETRY_SEC:
                return
            self._failed.pop(key, None)
            self._pending[key] = self._gen
            self._seq += 1
            self._queue.put((priority, self._seq, self._gen, key))
        self._ensure_workers()

    # --- 내부 ---
    def _ensure_workers(self):
        if self._started:
            return
        self._started = True
        if requests is not None:
            try:
                self._session = requests.Session()
                adapter = HTTPAdapter(
                    pool_connections=4, pool_maxsize=self.NUM_WORKERS + 2
                )
                self._session.mount("https://", adapter)
                self._session.headers.update({"User-Agent": USER_AGENT})
            except Exception:
                self._session = None
        for _ in range(self.NUM_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()

    @staticmethod
    def cache_path(key):
        layer, z, x, y = key
        if layer == "esri":  # 예전 버전의 Esri 캐시 폴더 구조를 그대로 사용 (기존 캐시 재사용)
            return os.path.join(CACHE_DIR, str(z), str(x), f"{y}.jpg")
        return os.path.join(CACHE_DIR, layer, str(z), str(x), f"{y}.{LAYERS[layer]['ext']}")

    @staticmethod
    def _decode(data):
        try:
            return ui.Image.from_data(data) if data and len(data) > 200 else None
        except Exception:
            return None

    def _note_error(self, layer, text):
        if layer.startswith("vworld"):
            self.vworld_error = text

    def _download(self, key, path):
        layer, z, x, y = key
        url = tile_remote_url(layer, z, x, y)
        if not url:
            self._note_error(layer, "인증키가 필요해요")
            return None
        try:
            if self._session is not None:
                resp = self._session.get(url, timeout=(4, 8))
                if resp.status_code != 200:
                    if resp.status_code in (400, 401, 403):
                        self._note_error(layer, f"HTTP {resp.status_code} (키·사용 설정 확인)")
                    return None
                data = resp.content
            else:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):
                self._note_error(layer, f"HTTP {e.code} (키·사용 설정 확인)")
            return None
        if not is_valid_tile(data):
            self._note_error(layer, "응답 이상 (키 확인)")
            return None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except OSError:
            pass  # 캐시 저장에 실패해도 화면에는 표시
        return data

    def _load(self, key):
        path = self.cache_path(key)
        img = None
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    img = self._decode(f.read())
            except OSError:
                img = None
            if img is None:  # 깨진 캐시 파일 정리
                try:
                    os.remove(path)
                except OSError:
                    pass
        if img is None:
            img = self._decode(self._download(key, path))
        return img

    def _worker(self):
        while True:
            _prio, _seq, gen, key = self._queue.get()
            if gen != self._gen:
                continue  # 오래된 요청
            img = None
            try:
                img = self._load(key)
            except Exception:
                img = None
            with self._lock:
                if self._pending.get(key) == gen:
                    del self._pending[key]
                if img is not None:
                    if key[0].startswith("vworld"):
                        self.vworld_error = ""
                    self._mem[key] = img
                    self._mem.move_to_end(key)
                    while len(self._mem) > self.MAX_MEM:
                        self._mem.popitem(last=False)
                    self._failed.pop(key, None)
                else:
                    self._failed[key] = time.time()
                self.version += 1


# ---------------------------------------------------------------------------
# 지도 캔버스
# ---------------------------------------------------------------------------

class CompassBarView(ui.View):
    """지도 상단의 방위 띠 (trekker 의 CompassBar 와 같은 모양).
    화면 '위쪽'이 가리키는 방위를 가운데에 두고 좌우 120° 범위의 눈금과 N/NE/E/SE/S/SW/W/NW 를 보여준다."""

    SPAN = 120.0
    FADE = 0.30    # 양쪽 끝에서 폭의 이만큼(30%) 구간에 걸쳐 서서히 흐려짐
    NAMES = {0: "N", 45: "NE", 90: "E", 135: "SE", 180: "S", 225: "SW", 270: "W", 315: "NW"}

    def __init__(self):
        super().__init__(bg_color="clear")
        self.touch_enabled = False     # 터치는 아래 지도로 통과 (이동·회전에 방해되지 않게)
        self.up_dir = 0.0

    def set_dir(self, d):
        d = float(d) % 360.0
        if abs(d - self.up_dir) < 0.05:
            return
        self.up_dir = d
        self.set_needs_display()

    def _fade(self, x, w):
        f = min(x, w - x) / (w * self.FADE)
        if f >= 1.0:
            return 1.0
        if f <= 0.0:
            return 0.0
        return f * f * (3.0 - 2.0 * f)      # smoothstep

    def draw(self):
        w, h = self.width, self.height
        if w <= 0 or h <= 0:
            return
        ppd = w / self.SPAN
        cx = w / 2.0
        half = self.SPAN / 2.0 + 6
        for a in range(0, 360, 5):
            off = ((a - self.up_dir + 540.0) % 360.0) - 180.0
            if abs(off) > half:
                continue
            x = cx + off * ppd
            fade = self._fade(x, w)
            if fade <= 0.02:
                continue
            halo_f = (1, 1, 1, 0.9 * fade)
            if a % 45 == 0:
                name = self.NAMES[a]
                if name == "N":
                    font, color = ("<System-Bold>", 16), (0.85, 0.1, 0.1, 1.0)
                else:
                    font, color = ("<System-Bold>", 14), (0, 0, 0, 1.0)
                color = (color[0], color[1], color[2], color[3] * fade)
                tw, th = ui.measure_string(name, font=font)
                y = (h - th) / 2.0
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, 1), (-1, 1), (1, -1)):
                    ui.draw_string(name, rect=(x - 20 + dx, y + dy, 40, th), font=font,
                                   color=halo_f, alignment=ui.ALIGN_CENTER)
                ui.draw_string(name, rect=(x - 20, y, 40, th), font=font,
                               color=color, alignment=ui.ALIGN_CENTER)
            else:
                if abs(((a + 22.5) % 45.0) - 22.5) < 6:
                    continue          # 방위 글자와 겹치는 눈금은 생략
                major = (a % 15 == 0)
                th = h * (0.42 if major else 0.28)
                ty = (h - th) / 2.0
                ui.set_color(halo_f)
                ui.Path.rect(x - 1.5, ty - 1, 3, th + 2).fill()
                ui.set_color((0, 0, 0, (1.0 if major else 0.8) * fade))
                ui.Path.rect(x - 0.75, ty, 1.5, th).fill()

        # 가운데 위쪽의 삼각형 지시 표시
        ui.set_color((1, 1, 1, 0.9))
        t1 = ui.Path()
        t1.move_to(cx - 7, 0)
        t1.line_to(cx + 7, 0)
        t1.line_to(cx, 9)
        t1.close()
        t1.fill()
        ui.set_color((0, 0, 0, 1.0))
        t2 = ui.Path()
        t2.move_to(cx - 5, 0)
        t2.line_to(cx + 5, 0)
        t2.line_to(cx, 6.5)
        t2.close()
        t2.fill()


class CompassView(ui.View):
    """지도 회전 각도를 보여주는 작은 나침반. 탭하면 북쪽이 위로 오게 되돌린다."""

    def __init__(self):
        super().__init__(bg_color="clear")
        self.angle = 0.0      # 지도가 시계 방향으로 회전한 각도(라디안)
        self.on_tap = None

    def draw(self):
        w, h = self.width, self.height
        ui.set_color(TrackCanvasView.OVERLAY_BG)
        ui.Path.oval(0, 0, w, h).fill()
        r = min(w, h) * 0.30
        with ui.GState():
            ui.concat_ctm(ui.Transform.translation(w * 0.5, h * 0.5))
            ui.concat_ctm(ui.Transform.rotation(self.angle))  # 북쪽 바늘은 지도와 함께 돈다
            north = ui.Path()
            north.move_to(0, -r)
            north.line_to(-r * 0.42, r * 0.12)
            north.line_to(r * 0.42, r * 0.12)
            north.close()
            ui.set_color("#FF3B30")
            north.fill()
            south = ui.Path()
            south.move_to(0, r)
            south.line_to(-r * 0.42, -r * 0.12)
            south.line_to(r * 0.42, -r * 0.12)
            south.close()
            ui.set_color("#FFFFFF")
            south.fill()

    def touch_ended(self, touch):
        if self.on_tap:
            self.on_tap()


class TrackCanvasView(ui.View):
    """위성/지형 타일 위에 GPX 경로를 그리는 지도 뷰.

    - 한 손가락 드래그: 지도 이동 / 두 손가락: 이동 + 확대·축소 + 회전(비틀기)
    - 그리기 모드(우상단 ✏️): 한 손가락·펜으로 경로를 그림 (두 손가락은 여전히 이동·확대·회전)
    - 🗺 버튼: 지도 종류 선택 (VWorld 키 설정 포함), 나침반: 북쪽을 위로
    - 보기 상태는 (zf: 연속 줌 레벨, cx/cy: 화면 중심의 정규화 메르카토르 좌표, rot: 회전)로 관리하고,
      경로 Path는 한 번만 만들어 두고 그릴 때 변환(CTM)만 바꿔서 이동·확대·회전이 빠르다.
    """

    MAX_TILES = 160            # 화면이 큰 아이패드에서 회전해도 여백까지 미리 그릴 수 있도록
    ATTACH_R = 15.0                 # 그리기 모드에서 경로 양끝의 '이어 그리기 원' 반지름(px): 이 원 안에서 시작/끝나면 이어진다
    OVERLAY_BG = "rgba(20, 24, 30, 0.62)"
    ROT_UNLOCK = math.radians(10)   # 이 각도 이상 비틀어야 회전 시작 (확대하다 살짝 돌아가는 것 방지)
    ROT_SNAP = math.radians(5)      # 손을 뗄 때 북쪽에 이 각도 이내면 북쪽으로 맞춤

    def __init__(self, frame):
        super().__init__(frame=frame, bg_color="#1D2630")
        self.corner_radius = 10
        self.border_color = "#DCE1E7"
        self.border_width = 1
        self.clip_to_bounds = True
        self.multitouch_enabled = True

        self.points = []
        self.norm_pts = []
        self.start_idx = 0
        self.end_idx = 0
        self.reverse_view = False

        # 보기 상태
        self.cx, self.cy = latlon_to_norm(DEFAULT_VIEW[0], DEFAULT_VIEW[1])
        self.zf = DEFAULT_VIEW[2]
        self.rot = 0.0
        self._auto_fit = False
        self.layer = DEFAULT_LAYER

        # 검색 결과 표시 (lat, lon, 이름)
        self.marker = None
        self.my_loc = None            # 현재 위치 (lat, lon, 정확도 m)
        self.prof_on = False          # 고도 그래프 표시
        self._track_ver = 0
        self._elev = None
        self._elev_key = None
        self._prof_img = None
        self._prof_key = None
        self._loc_polling = False
        self._loc_tries = 0

        # 모드: None(보기) / "draw"(새 경로 그리기) / "edit"(구간 삭제·이어 그리기)
        self.mode = None
        self.edit_sub = "delete"      # "delete": 두 지점을 탭해 사이 삭제 / "join": 끊긴 두 지점을 그려서 잇기
        self._pick = []               # 구간 삭제에서 고른 포인트 번호(최대 2개)
        self.gaps = []                # 끊긴 곳 [(i, i+1), ...]
        self._flash_text = ""
        self._flash_until = 0.0
        self._flash_drawn = False

        # 콜백 (소유 뷰가 연결)
        self.on_stroke = None
        self.on_undo = None
        self.on_clear = None
        self.on_delete_range = None
        self.on_join = None
        self.on_elevation = None
        self.on_vworld_setup = None

        self.loader = TileLoader()
        self._seen_version = 0
        self._snap = None             # 미리 그려 둔 지도+전체경로 이미지 (이동·회전 중에는 이 이미지를 변환만 함)
        self._snap_stale = True
        self._no_ctx = False          # 이미지 컨텍스트를 못 쓰는 환경이면 예전처럼 직접 그림
        self._tile_stats = (0, 0, 0)  # 로드됨, 전체, 실패
        self._tile_z = None
        self._last_tile_z = None
        self._last_size = (0.0, 0.0)

        self._thin_key = None         # 얇게 줄인 경로를 계산한 보기 상태
        self._thin_state = None
        self._thin_wh = (0.0, 0.0)
        self._thin_idx = []
        self._thin_pts = []
        self._thin_breaks = set()
        self._path_cache = {}

        # 원형 나침반 (회전할 때 화면 중앙에 2초 표시)
        self._compass_until = 0.0
        self._compass_drawn = False
        self._dial_cache = {}

        # 터치 상태
        self._last_touch_t = 0.0      # 마지막 터치 이벤트 시각 (끝 이벤트가 사라진 경우를 복구하는 데 사용)
        self._retry_count = 0
        self._touches = {}
        self._tinfo = {}              # 터치별 정보 (시작 시각, 이동 거리, 펜슬 여부, 반경)
        self._ignored = set()         # 손바닥으로 보고 무시하는 터치
        self._stroke_tid = None       # 지금 선을 그리고 있는 터치
        self._live = []
        self._live_path = None        # 그리는 선의 Path (점이 늘 때마다 이어 붙임)
        self._live_path_n = 0
        self._runs = []               # 고도 적용 전 새로 그린 구간
        self._run_cache = {}
        self._run_cache_key = None
        self._multi = False
        self._interacting = False
        self._pinch = None
        self._tap_start = (0.0, 0.0)
        self._tap_t = 0.0
        self._tap_moved = False

        self.compass_bar = CompassBarView()      # 상단 방위 띠
        self.add_subview(self.compass_bar)
        self.pen_btn = self._make_overlay_button("✏️", self._toggle_draw, 20)
        self.edit_btn = self._make_overlay_button("✂️", self._toggle_edit, 18)
        self.layer_btn = self._make_overlay_button("🗺", self._toggle_layer_menu, 18)
        self.compass = CompassView()
        self.compass.on_tap = self._reset_north
        self.add_subview(self.compass)
        self.prof_btn = self._make_overlay_button("", self._toggle_profile, 18)   # 고도 그래프 켜기/끄기
        try:
            self.prof_btn.image = make_profile_icon(24, "white")
        except Exception:
            self.prof_btn.title = "⛰"
        self.locate_btn = self._make_overlay_button("", self._locate, 18)   # 현재 위치로 이동
        try:
            self.locate_btn.image = make_locate_icon(24, "white", 2.0)
        except Exception:
            self.locate_btn.title = "◎"

        # 왼쪽 아래 도구 줄 (모드에 따라 보임)
        self.undo_btn = self._make_tool_button("↶", self._undo)
        self.clear_btn = self._make_tool_button("🗑", self._clear)
        self.elev_btn = self._make_tool_button("⛰ 고도", self._elevation)
        self.del_btn = self._make_tool_button("구간 삭제", self._pick_delete_mode)
        self.join_btn = self._make_tool_button("이어 그리기", self._pick_join_mode)
        self.confirm_btn = self._make_tool_button("삭제", self._confirm_delete, "#FF3B30")
        self.cancel_btn = self._make_tool_button("취소", self._cancel_pick)
        self._refresh_toolbar()

        self.layer_menu = ui.View(bg_color="rgba(20, 24, 30, 0.88)")
        self.layer_menu.corner_radius = 12
        self.layer_menu.hidden = True
        self.add_subview(self.layer_menu)

    def _make_overlay_button(self, title, action, font_size):
        b = ui.Button()
        b.title = title
        b.font = ("<System-Bold>", font_size)
        b.tint_color = "#FFFFFF"
        b.background_color = self.OVERLAY_BG
        b.corner_radius = 20
        b.action = action
        self.add_subview(b)
        return b

    def _make_tool_button(self, title, action, bg=None):
        b = ui.Button()
        b.title = title
        b.font = ("<System-Bold>", 14)
        b.tint_color = "#FFFFFF"
        b.background_color = bg or self.OVERLAY_BG
        b.corner_radius = 18
        b.action = action
        b.hidden = True
        self.add_subview(b)
        return b

    # --- 그리기 / 편집 모드 ---
    def _draws(self):
        """한 손가락 드래그가 '선 그리기'로 동작하는 모드인지 (새 경로 그리기, 이어 그리기)"""
        return self.mode == "draw" or (self.mode == "edit" and self.edit_sub == "join")

    def _toggle_draw(self, sender):
        self._hide_layer_menu()
        self.set_mode(None if self.mode == "draw" else "draw")

    def _toggle_edit(self, sender):
        self._hide_layer_menu()
        self.set_mode(None if self.mode == "edit" else "edit")

    def set_mode(self, mode):
        self.mode = mode
        self._live = []
        self._pick = []
        self.pen_btn.background_color = "#007AFF" if mode == "draw" else self.OVERLAY_BG
        self.edit_btn.background_color = "#007AFF" if mode == "edit" else self.OVERLAY_BG
        self._refresh_toolbar()
        self.set_needs_display()

    def _pick_delete_mode(self, sender):
        self.edit_sub = "delete"
        self._pick = []
        self._live = []
        self._refresh_toolbar()
        self.set_needs_display()

    def _pick_join_mode(self, sender):
        self.edit_sub = "join"
        self._pick = []
        self._live = []
        self._refresh_toolbar()
        self.set_needs_display()

    def _refresh_toolbar(self):
        h = self.height
        y1, y2 = h - 44, h - 88
        for b in (self.del_btn, self.join_btn, self.undo_btn, self.clear_btn,
                  self.confirm_btn, self.cancel_btn, self.elev_btn):
            b.hidden = True
        if self.mode == "edit":
            self.del_btn.frame = (8, y1, 72, 36)
            self.join_btn.frame = (86, y1, 88, 36)
            self.undo_btn.frame = (180, y1, 40, 36)
            self.elev_btn.frame = (226, y1, 68, 36)
            self.del_btn.background_color = "#007AFF" if self.edit_sub == "delete" else self.OVERLAY_BG
            self.join_btn.background_color = "#007AFF" if self.edit_sub == "join" else self.OVERLAY_BG
            for b in (self.del_btn, self.join_btn, self.undo_btn, self.elev_btn):
                b.hidden = False
            if self.edit_sub == "delete" and len(self._pick) == 2:
                i, j = sorted(self._pick)
                self.confirm_btn.title = f"✂️ {j - i + 1:,}개 삭제"
                self.confirm_btn.frame = (8, y2, 136, 36)
                self.cancel_btn.frame = (150, y2, 56, 36)
                self.confirm_btn.hidden = False
                self.cancel_btn.hidden = False
        elif self.mode == "draw":
            self.undo_btn.frame = (8, y1, 44, 36)
            self.clear_btn.frame = (58, y1, 44, 36)
            self.elev_btn.frame = (108, y1, 68, 36)
            self.undo_btn.hidden = False
            self.clear_btn.hidden = False
            self.elev_btn.hidden = False

    def _undo(self, sender):
        if self.on_undo:
            self.on_undo()

    def _clear(self, sender):
        if self.on_clear:
            self.on_clear()

    def _elevation(self, sender):
        if self.on_elevation:
            self.on_elevation()

    def _confirm_delete(self, sender):
        if len(self._pick) != 2:
            return
        i, j = sorted(self._pick)
        self._pick = []
        self._refresh_toolbar()
        self.set_needs_display()
        if self.on_delete_range:
            self.on_delete_range(i, j)

    def _cancel_pick(self, sender):
        self._pick = []
        self._refresh_toolbar()
        self.set_needs_display()

    def flash(self, text, secs=2.6):
        """잠깐 보이는 안내 문구"""
        self._flash_text = text
        self._flash_until = time.time() + secs
        self._kick()
        self.set_needs_display()

    def _flash_visible(self):
        return time.time() < self._flash_until

    # --- 지도 종류 선택 ---
    def _toggle_layer_menu(self, sender):
        if self.layer_menu.hidden:
            self._show_layer_menu()
        else:
            self._hide_layer_menu()

    def _hide_layer_menu(self):
        if not self.layer_menu.hidden:
            self.layer_menu.hidden = True

    def _show_layer_menu(self):
        menu = self.layer_menu
        for sub in list(menu.subviews):
            menu.remove_subview(sub)

        rows = []   # (제목, 동작 이름, 활성 여부)
        for lid, info in LAYERS.items():
            if lid.startswith("vworld") and not VWORLD_KEY:
                continue
            rows.append((info["name"], lid, lid == self.layer))
        if not VWORLD_KEY:
            rows.append(("국토부 지도 (키 필요)", "@vworld", False))
        rows.append(("VWorld 키 설정…", "@vworld", False))

        row_h, pad = 38, 6
        menu_w = min(230, max(140, self.width - 70))
        for i, (title, name, active) in enumerate(rows):
            b = ui.Button()
            b.title = ("✓ " if active else "") + title
            b.name = name
            b.font = ("<System-Bold>" if active else "<System>", 14)
            b.tint_color = "#FFFFFF"
            b.background_color = "#007AFF" if active else "rgba(255,255,255,0.10)"
            b.corner_radius = 8
            b.frame = (pad, pad + i * (row_h + 4), menu_w - pad * 2, row_h)
            b.action = self._pick_layer
            menu.add_subview(b)
        menu_h = pad * 2 + len(rows) * (row_h + 4) - 4
        menu.frame = (self.width - 56 - menu_w, 134, menu_w, menu_h)
        menu.hidden = False

    def _pick_layer(self, sender):
        self._hide_layer_menu()
        if sender.name == "@vworld":
            if self.on_vworld_setup:
                self.on_vworld_setup()
            return
        self.set_layer(sender.name)

    def set_layer(self, layer_id):
        if layer_id not in LAYERS or layer_id == self.layer:
            return
        self.layer = layer_id
        self.loader.new_generation()
        self._last_tile_z = None
        self._snap_stale = True
        self._kick()
        self.set_needs_display()

    def refresh_tiles(self):
        """VWorld 키를 바꾼 뒤 등: 실패 기록을 지우고 타일을 다시 요청"""
        self.loader.clear_failed()
        self.loader.vworld_error = ""
        self.loader.new_generation()
        self._last_tile_z = None
        self._snap_stale = True
        self._kick()
        self.set_needs_display()

    # --- 좌표 변환 (회전 포함) ---
    def _scale(self):
        """정규화 좌표 1.0 당 화면 길이(pt)"""
        return 256.0 * (2.0 ** self.zf)

    @staticmethod
    def _rv(dx, dy, ang):
        c, s = math.cos(ang), math.sin(ang)
        return dx * c - dy * s, dx * s + dy * c

    def _clamp_view(self):
        self.zf = max(ZF_MIN, min(ZF_MAX, self.zf))
        self.cx = max(0.0, min(1.0, self.cx))
        self.cy = max(0.0, min(1.0, self.cy))

    def _set_rot(self, ang, show=True):
        ang = (ang + math.pi) % (2 * math.pi) - math.pi
        if ang == self.rot:
            return
        self.rot = ang
        self.compass.angle = ang
        self.compass.set_needs_display()
        # 화면 위쪽이 가리키는 방위 = 지도가 시계 방향으로 돈 각도의 반대
        self.compass_bar.set_dir(-math.degrees(ang))
        if show:
            self._compass_until = time.time() + 2.0   # 마지막 회전 후 2초 동안 원형 나침반 표시
            self._kick()

    def _norm_to_screen(self, nx, ny):
        s = self._scale()
        rx, ry = self._rv((nx - self.cx) * s, (ny - self.cy) * s, self.rot)
        return rx + self.width * 0.5, ry + self.height * 0.5

    def _screen_to_norm(self, x, y):
        s = self._scale()
        ux, uy = self._rv(x - self.width * 0.5, y - self.height * 0.5, -self.rot)
        return self.cx + ux / s, self.cy + uy / s

    def _screen_xy(self, idx):
        nx, ny = self.norm_pts[idx]
        return self._norm_to_screen(nx, ny)

    def fit_to_track(self):
        if not self.norm_pts or self.width <= 20 or self.height <= 20:
            return
        xs = [p[0] for p in self.norm_pts]
        ys = [p[1] for p in self.norm_pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        pad = 18.0
        dw = max(self.width - pad * 2, 20.0)
        dh = max(self.height - pad * 2, 20.0)
        span_x = max(max_x - min_x, 1e-9)
        span_y = max(max_y - min_y, 1e-9)
        zf = min(math.log(dw / (256.0 * span_x), 2), math.log(dh / (256.0 * span_y), 2))
        self.zf = min(zf, 16.0)
        self.cx = (min_x + max_x) * 0.5
        self.cy = (min_y + max_y) * 0.5
        self._set_rot(0.0, show=False)
        self._clamp_view()
        self._auto_fit = True
        self._snap_stale = True
        self._kick()

    def goto(self, lat, lon, zf=16.0):
        """검색 결과 등으로 지도를 이동 (회전은 유지)"""
        self.cx, self.cy = latlon_to_norm(lat, lon)
        self.zf = zf
        self._clamp_view()
        self._auto_fit = False
        self._snap_stale = True
        self._kick()
        self.set_needs_display()

    def set_marker(self, lat, lon, name=""):
        self.marker = (lat, lon, name or "")
        self.set_needs_display()

    def _reset_north(self):
        # 화면 중심 기준으로 북쪽을 위로
        self._set_rot(0.0)
        self._snap_stale = True
        self.set_needs_display()

    def layout(self):
        w, h = self.width, self.height
        self.compass_bar.frame = (0, 2, w, 34)
        self.pen_btn.frame = (w - 48, 42, 40, 40)
        self.edit_btn.frame = (w - 48, 88, 40, 40)
        self.layer_btn.frame = (w - 48, 134, 40, 40)
        self.compass.frame = (w - 48, 180, 40, 40)
        self.prof_btn.frame = (w - 48, 226, 40, 40)
        self.locate_btn.frame = (w - 48, h - 76, 40, 40)
        self._refresh_toolbar()

        cur_size = (round(w, 1), round(h, 1))
        if cur_size != self._last_size:
            self._last_size = cur_size
            self._snap_stale = True
            if w > 20 and h > 20:
                if self.points and self._auto_fit:
                    self.fit_to_track()
                self.set_needs_display()

    # --- 경로 데이터 ---
    def set_track(self, points, fit=True, gaps=()):
        self.points = points or []
        self._track_ver += 1
        self._runs = self._build_runs()
        self.gaps = list(gaps)[:300]
        self._pick = []
        self._refresh_toolbar()
        self.start_idx = 0
        self.end_idx = max(len(self.points) - 1, 0)
        self._build_track()
        if fit and self.norm_pts:
            self.fit_to_track()
        self._snap_stale = True
        self.set_needs_display()

    def _build_track(self):
        norm, last = [], None
        for p in self.points:
            if p["lat"] is not None and p["lon"] is not None:
                last = latlon_to_norm(p["lat"], p["lon"])
            norm.append(last)
        first = next((n for n in norm if n is not None), None)
        self.norm_pts = [n if n is not None else first for n in norm] if first else []

        self._path_cache.clear()
        self._thin_key = None
        self._snap_stale = True

    def set_range(self, start_idx, end_idx):
        if self.start_idx == start_idx and self.end_idx == end_idx:
            return
        self.start_idx = start_idx
        self.end_idx = end_idx
        self.set_needs_display()

    def set_reversed(self, flag):
        if self.reverse_view != bool(flag):
            self.reverse_view = bool(flag)
            self.set_needs_display()

    # --- 타일 갱신 타이머 (타일이 도착했을 때만 다시 그림) ---
    def _kick(self):
        if self.update_interval != 0.12:
            self.update_interval = 0.12

    def _compass_visible(self):
        if self._pinch and self._pinch.get("rot_on"):
            return True
        return time.time() < self._compass_until

    def update(self):
        now = time.time()
        # 손가락을 뗀 이벤트가 전달되지 않아도(시스템 제스처, 창 이동 등) 지도가 낡은 이미지로 멈춰 있지 않도록 복구
        if self._interacting and now - self._last_touch_t > 0.6:
            self._interacting = False
            self._snap_stale = True
            self.set_needs_display()
        if self._touches and now - self._last_touch_t > 5.0:
            self._finish_gesture()        # 끝나지 않은 채 남은 터치 정리

        v = self.loader.version
        if v != self._seen_version:
            self._seen_version = v
            self._retry_count = 0
            self._snap_stale = True
            self.set_needs_display()
        elif (self._compass_visible() or self._compass_drawn
              or self._flash_visible() or self._flash_drawn):
            self.set_needs_display()      # 나침반·안내 문구를 보이고/숨기는 타이밍
        else:
            loaded, total, failed = self._tile_stats
            if (not self._interacting and total and loaded < total and not failed
                    and self.loader.pending_count() == 0 and self._retry_count < 5):
                self._retry_count += 1    # 요청이 사라진 타일이 있으면 다시 그리면서 재요청
                self._snap_stale = True
                self.set_needs_display()
            elif self.loader.pending_count() == 0 and not self._interacting and not self._touches:
                self.update_interval = 0.0

    # --- 터치: 이동 / 확대·회전 / 그리기 (애플 펜슬·손바닥 대응) ---
    @staticmethod
    def _touch_meta(touch):
        """터치 종류(펜슬이면 True, 손가락이면 False, 알 수 없으면 None)와 접촉 반경"""
        kind = None
        for attr in ("touch_type", "type"):
            v = getattr(touch, attr, None)
            if v is not None:
                t = str(v).lower()
                kind = ("pencil" in t) or ("stylus" in t) or t == "2"
                break
        try:
            r = float(getattr(touch, "radius", 0) or 0)
        except (TypeError, ValueError):
            r = 0.0
        return kind, r

    def _start_touch(self, tid, x, y, meta, draws):
        self._touches[tid] = (x, y)
        self._tinfo[tid] = meta
        self._multi = False
        self._pinch = None
        self._tap_start = (x, y)
        self._tap_t = time.time()
        self._tap_moved = False
        self._live = [(x, y)] if draws else []
        self._live_path = None
        self._stroke_tid = tid if draws else None

    def touch_began(self, touch):
        self._hide_layer_menu()
        tid = touch.touch_id
        x, y = touch.location.x, touch.location.y
        kind, rad = self._touch_meta(touch)
        now = time.time()
        if self._touches and now - self._last_touch_t > 2.5:
            # 오래 전에 끝났어야 할 터치(끝 이벤트가 오지 않음)가 남아 있으면 정리해서 새 터치를 정상 처리
            self._touches.clear()
            self._tinfo.clear()
            self._ignored.clear()
            self._multi = False
            self._pinch = None
            self._stroke_tid = None
            self._live = []
            self._interacting = False
        self._last_touch_t = now
        meta = {"t0": now, "len": 0.0, "pencil": kind, "r": rad, "peak": 0.0, "last_t": now}
        draws = self._draws()

        if self._touches and draws:
            cur = self._stroke_tid
            cm = self._tinfo.get(cur) if cur is not None else None
            if kind is True:
                # 펜슬이 닿으면 그때까지 닿아 있던 손바닥·손가락은 모두 무시하고 펜슬로 그린다
                self._ignored.update(self._touches)
                self._touches.clear()
                self._tinfo.clear()
                self._start_touch(tid, x, y, meta, draws)
                return
            if cm is not None:
                if cm["pencil"] is True:
                    self._ignored.add(tid)
                    return
                age = now - cm["t0"]
                has_r = cm["r"] > 0 and rad > 0
                if has_r and rad >= cm["r"] * 1.6:
                    self._ignored.add(tid)       # 새 터치가 훨씬 넓다 = 손바닥
                    return
                # 지금 선을 그리는 터치가 '진행 중'인가: 이미 어느 정도 움직였고, 빠르거나 꾸준하고, 방금까지 움직였다
                active = (cm["len"] >= 12 and (cm["peak"] >= 120 or cm["len"] / max(age, 0.2) >= 30)
                          and now - cm["last_t"] < 1.0)
                old_is_palm = has_r and cm["r"] >= rad * 1.6
                if old_is_palm or (not active and age > 0.35):
                    # 기존 터치는 손바닥(넓거나 가만히/천천히 있던 터치) -> 새로 닿은 터치(펜)로 그린다
                    self._ignored.add(cur)
                    self._touches.pop(cur, None)
                    self._tinfo.pop(cur, None)
                    self._start_touch(tid, x, y, meta, draws)
                    return
                if active:
                    self._ignored.add(tid)       # 그리던 선이 진행 중이면 새 터치는 손바닥으로 보고 무시
                    return
            # 그 밖: 거의 동시에 닿은 두 손가락 -> 아래의 이동·확대·회전

        if self._touches:
            # 두 번째 터치: 이동 + 확대·회전 (막 시작한 선은 버림)
            self._touches[tid] = (x, y)
            self._tinfo[tid] = meta
            self._multi = True
            self._live = []
            self._stroke_tid = None
            self._begin_pinch()
            return
        self._start_touch(tid, x, y, meta, draws)

    def touch_moved(self, touch):
        tid = touch.touch_id
        self._last_touch_t = time.time()
        if tid in self._ignored or tid not in self._touches:
            return
        x, y = touch.location.x, touch.location.y
        ox, oy = self._touches[tid]
        self._touches[tid] = (x, y)
        meta = self._tinfo.get(tid)
        if meta is not None:
            now = time.time()
            step = math.hypot(x - ox, y - oy)
            meta["len"] += step
            speed = step / max(now - meta["last_t"], 0.008)
            if speed > meta["peak"]:
                meta["peak"] = speed
            meta["last_t"] = now

        if math.hypot(x - self._tap_start[0], y - self._tap_start[1]) > 8:
            self._tap_moved = True

        if len(self._touches) >= 2:
            self._update_pinch()
        elif self._multi:
            if not self._draws():  # 확대 후 남은 한 손가락으로 계속 이동
                self._pan(x - ox, y - oy)
        elif self._draws():
            if tid != self._stroke_tid:
                return
            lx, ly = self._live[-1] if self._live else (x, y)
            if math.hypot(x - lx, y - ly) >= 1.2:
                self._live.append((x, y))
                if self._live_path is not None and self._live_path_n == len(self._live) - 1:
                    self._live_path.line_to(x, y)       # 전체를 다시 만들지 않고 이어 붙임
                    self._live_path_n += 1
                self._interacting = True   # 그리는 동안은 타일이 도착해도 지도 이미지를 다시 만들지 않음 (끊김 방지)
                self._kick()
                self.set_needs_display()
        else:
            self._pan(x - ox, y - oy)

    def _end_touch(self, touch, cancelled):
        tid = touch.touch_id
        self._last_touch_t = time.time()
        if tid in self._ignored:
            self._ignored.discard(tid)    # 무시하던 터치(손바닥)가 끝남
            return
        if tid not in self._touches:
            return
        was = len(self._touches)
        self._touches.pop(tid, None)
        self._tinfo.pop(tid, None)

        if was == 1:
            draws = self._draws()
            mode = self.mode
            stroke = self._live if (not self._multi and draws and tid == self._stroke_tid) else None
            tapped = (
                not cancelled and not self._multi and not self._tap_moved
                and time.time() - self._tap_t < 0.5
            )
            tap_xy = (touch.location.x, touch.location.y)
            self._finish_gesture()
            # 시스템이 터치를 취소해도(손바닥 인식 등) 그리던 선은 살린다
            if stroke:
                if mode == "edit":
                    self._commit_join(stroke)
                else:
                    self._commit_stroke(stroke)
            elif tapped and mode == "edit" and not draws:
                self._pick_tap(*tap_xy)
            elif tapped and not draws:
                if self.marker and self._hit_marker(*tap_xy):
                    self.marker = None          # 검색 위치 표시를 탭하면 지움
                    self.set_needs_display()
                elif self.my_loc and self._hit_my_loc(*tap_xy):
                    self.my_loc = None          # 현재 위치 표시를 탭하면 지움
                    self.set_needs_display()
                elif self.loader.has_failed():
                    # 일부 타일이 실패한 상태에서 지도를 탭하면 다시 시도
                    self.loader.clear_failed()
                    self._kick()
        elif len(self._touches) >= 2:
            self._begin_pinch()
        else:
            self._pinch = None

    def touch_ended(self, touch):
        self._end_touch(touch, False)

    def touch_cancelled(self, touch):
        self._end_touch(touch, True)

    def _finish_gesture(self):
        self._touches.clear()
        self._tinfo.clear()
        self._stroke_tid = None
        self._live = []
        self._multi = False
        self._pinch = None
        self._interacting = False
        if self.rot != 0.0 and abs(self.rot) < self.ROT_SNAP:
            self._set_rot(0.0)      # 북쪽 근처에서 손을 떼면 정북으로
        self._snap_stale = True
        self.set_needs_display()
        self._kick()

    def _pan(self, dx, dy):
        if dx == 0 and dy == 0:
            return
        s = self._scale()
        mx, my = self._rv(dx, dy, -self.rot)   # 화면 이동량 -> 지도 평면 이동량
        self.cx -= mx / s
        self.cy -= my / s
        self._clamp_view()
        self._auto_fit = False
        self._interacting = True
        self._kick()
        self.set_needs_display()

    def _begin_pinch(self):
        ids = sorted(self._touches)[:2]
        if len(ids) < 2:
            self._pinch = None
            return
        (x1, y1), (x2, y2) = self._touches[ids[0]], self._touches[ids[1]]
        mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
        ax, ay = self._screen_to_norm(mx, my)
        self._pinch = {
            "ids": ids,
            "d0": max(math.hypot(x2 - x1, y2 - y1), 1.0),
            "zf0": self.zf,
            "rot0": self.rot,
            "ang0": math.atan2(y2 - y1, x2 - x1),
            "rot_on": False,
            # 두 손가락 중간 지점 아래에 있던 지도 좌표 (확대·회전해도 이 점이 손가락 밑에 유지됨)
            "ax": ax,
            "ay": ay,
        }

    def _update_pinch(self):
        pc = self._pinch
        if not pc or any(i not in self._touches for i in pc["ids"]):
            return
        (x1, y1), (x2, y2) = self._touches[pc["ids"][0]], self._touches[pc["ids"][1]]
        d = max(math.hypot(x2 - x1, y2 - y1), 1.0)
        mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5

        ang = math.atan2(y2 - y1, x2 - x1)
        delta = (ang - pc["ang0"] + math.pi) % (2 * math.pi) - math.pi
        if not pc["rot_on"]:
            if abs(delta) >= self.ROT_UNLOCK:
                pc["rot_on"] = True
                pc["ang0"] = ang      # 회전이 풀린 시점을 기준으로 삼아 튀지 않게
            delta = 0.0
        rot = pc["rot0"] + delta
        self._set_rot(rot)

        self.zf = max(ZF_MIN, min(ZF_MAX, pc["zf0"] + math.log(d / pc["d0"], 2)))
        s = self._scale()
        ux, uy = self._rv(mx - self.width * 0.5, my - self.height * 0.5, -self.rot)
        self.cx = pc["ax"] - ux / s
        self.cy = pc["ay"] - uy / s
        self._clamp_view()
        self._auto_fit = False
        self._interacting = True
        self._kick()
        self.set_needs_display()

    def _commit_stroke(self, pts):
        if len(pts) < 2:
            return
        length = sum(
            math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
            for i in range(1, len(pts))
        )
        if length < 8:  # 점 찍기/떨림 정도는 무시
            return
        simp = simplify_rdp(pts, 1.5)
        if len(simp) < 2:
            return
        out = []
        for x, y in simp:
            nx, ny = self._screen_to_norm(x, y)
            out.append(norm_to_latlon(nx, max(0.0, min(1.0, ny))))
        found = self._find_attach(simp)
        if found is not None:
            kind, data = found
            if kind == "bridge":
                # 끊긴 곳의 한쪽 끝 원에서 시작해 반대쪽 끝 원에서 끝남 -> 그 사이를 그린 선으로 잇는다
                lo, hi, rev = data
                inner = out[1:-1]
                if rev:
                    inner.reverse()
                if self.on_join:
                    self.on_join(lo, hi, inner, "draw")
                return
            idx, pos, rev = data
            if rev:
                out.reverse()      # 획의 '끝'이 원 안에서 끝났으면 뒤집어서, 항상 그 점에서 바깥쪽으로 향하게
            if self.on_stroke:
                self.on_stroke(out, (idx, pos))
            return
        if self.on_stroke:
            self.on_stroke(out, None)

    def _attach_points(self):
        """이어 그릴 수 있는 자리 [(포인트 번호, 'before'/'after')]: 경로의 시작·끝과, 끊긴 곳의 양쪽 끝
        'after' = 그 점 뒤에 새 점을 끼워 넣음(바깥쪽으로 이어 그림), 'before' = 그 점 앞에 끼워 넣음"""
        n = len(self.norm_pts)
        if n < 2:
            return []
        pts = {(0, "before"), (n - 1, "after")}
        for i, j in self.gaps[:150]:
            pts.add((i, "after"))
            pts.add((j, "before"))
        return sorted(pts)

    def _find_attach(self, simp):
        """획의 처음/끝이 이어 그리기 원(ATTACH_R) 안이면 판정:
        ('bridge', (앞 번호, 뒤 번호, 뒤집기)) = 끊긴 곳의 두 끝을 한 획으로 이음
        ('attach', (번호, 위치, 뒤집기)) = 한쪽 원에서 이어 그림"""
        cands = self._attach_points()
        if not cands or not simp:
            return None
        R = self.ATTACH_R
        pos_xy = {}

        def nearest(pt):
            best = None
            for idx, pos in cands:
                if idx not in pos_xy:
                    pos_xy[idx] = self._screen_xy(idx)
                x, y = pos_xy[idx]
                d = math.hypot(pt[0] - x, pt[1] - y)
                if d <= R and (best is None or d < best[0]):
                    best = (d, idx, pos)
            return best

        s0, e0 = nearest(simp[0]), nearest(simp[-1])
        if s0 and e0:
            if s0[1] + 1 == e0[1] and s0[2] == "after" and e0[2] == "before":
                return ("bridge", (s0[1], e0[1], False))
            if e0[1] + 1 == s0[1] and e0[2] == "after" and s0[2] == "before":
                return ("bridge", (e0[1], s0[1], True))
        best = None
        if s0:
            best = (s0[0], s0[1], s0[2], False)
        if e0 and (best is None or e0[0] < best[0]):
            best = (e0[0], e0[1], e0[2], True)
        return ("attach", (best[1], best[2], best[3])) if best else None

    def _draw_attach_hints(self):
        """그리기 모드: 모든 경로 조각의 양쪽 끝에 원을 그려서, 원 안에서 시작하거나 끝나면 이어진다는 것을 보여줌"""
        r = self.ATTACH_R
        w, h = self.width, self.height
        seen = set()
        for idx, pos in self._attach_points():
            if idx in seen:
                continue
            seen.add(idx)
            x, y = self._screen_xy(idx)
            if x < -r or x > w + r or y < -r or y > h + r:
                continue
            ui.set_color((1.0, 0.58, 0.0, 0.14))
            ui.Path.oval(x - r, y - r, 2 * r, 2 * r).fill()
            ring = ui.Path.oval(x - r, y - r, 2 * r, 2 * r)
            ring.line_width = 4.0
            ui.set_color((1, 1, 1, 0.85))
            ring.stroke()
            ring.line_width = 2.2
            ui.set_color("#FF9500")
            ring.stroke()

    # --- 고도 그래프 (반투명, 지도 이름 아래) ---
    PROF_W_MAX = 420
    PROF_H = 104

    def _toggle_profile(self, sender):
        self._hide_layer_menu()
        if len(self.norm_pts) < 2:
            self.flash("경로가 없어요 · GPX를 불러오거나 그려 주세요")
            return
        self.prof_on = not self.prof_on
        self.prof_btn.background_color = "#007AFF" if self.prof_on else self.OVERLAY_BG
        self.set_needs_display()

    def _profile_rect(self):
        """(x, y, w, h) — 지도 이름 표시줄 바로 아래, 오른쪽 버튼 줄은 피한다"""
        w = max(120.0, min(self.PROF_W_MAX, self.width - 64.0))
        return 8.0, 64.0, w, float(self.PROF_H)

    def _profile_visible(self):
        return self.prof_on and len(self.norm_pts) >= 2

    def _elev_data(self):
        """누적 거리·고도 데이터 (경로가 바뀔 때만 다시 계산)"""
        if self._elev_key == self._track_ver:
            return self._elev
        pts = self.points
        prefix = build_prefix_distances_km(pts)
        pairs = []
        for i, p in enumerate(pts):
            txt = p.get("ele")
            if not txt:
                continue
            try:
                pairs.append((prefix[i], float(txt)))
            except (TypeError, ValueError):
                continue
        total = prefix[-1] if prefix else 0.0
        prof = pairs
        if len(pairs) > 300:      # 그래프 폭보다 훨씬 촘촘하면 구간 평균으로 줄임
            b = int(math.ceil(len(pairs) / 300.0))
            prof = []
            for k in range(0, len(pairs), b):
                chunk = pairs[k : k + b]
                prof.append((sum(c[0] for c in chunk) / len(chunk), sum(c[1] for c in chunk) / len(chunk)))
            if prof[-1][0] < pairs[-1][0]:
                prof.append(pairs[-1])
        self._elev = {"prefix": prefix, "total": total, "prof": prof}
        self._elev_key = self._track_ver
        return self._elev

    @staticmethod
    def _nice_ticks(lo, hi, target=5):
        span = max(hi - lo, 1e-9)
        raw = span / target
        mag = 10 ** math.floor(math.log10(raw))
        step = mag
        for m in (1, 2, 2.5, 5, 10):
            step = m * mag
            if step >= raw:
                break
        v = math.ceil(lo / step - 1e-9) * step
        out = []
        while v <= hi + 1e-9 and len(out) < 12:
            out.append(round(v, 6))
            v += step
        return out

    def _ele_at_dist(self, prof, d):
        """그래프 데이터에서 거리 d(km)의 고도 (선형 보간)"""
        if not prof:
            return None
        ds = [p[0] for p in prof]
        k = bisect.bisect_left(ds, d)
        if k <= 0:
            return prof[0][1]
        if k >= len(prof):
            return prof[-1][1]
        d0, e0 = prof[k - 1]
        d1, e1 = prof[k]
        return e0 if d1 <= d0 else e0 + (e1 - e0) * (d - d0) / (d1 - d0)

    def _paint_profile(self, W, H):
        """(0, 0, W, H) 안에 고도 그래프를 그린다"""
        ui.set_color((0.07, 0.09, 0.12, 0.62))
        ui.Path.rounded_rect(0, 0, W, H, 10).fill()
        data = self._elev_data()
        prof, total, prefix = data["prof"], data["total"], data["prefix"]
        font = ("<System>", 10)
        txt = (1, 1, 1, 0.78)
        if len(prof) < 2 or total <= 0:
            msg = "고도 정보가 없어요"
            tw, th = ui.measure_string(msg, font=("<System-Bold>", 12))
            ui.draw_string(msg, rect=(0, (H - th) / 2, W, th), font=("<System-Bold>", 12),
                           color=txt, alignment=ui.ALIGN_CENTER)
            return

        px0, px1 = 32.0, W - 10.0
        py0, py1 = 9.0, H - 17.0
        es = [p[1] for p in prof]
        emin, emax = min(es), max(es)
        rng = max(emax - emin, 10.0)
        ylo, yhi = emin - rng * 0.1, emax + rng * 0.1
        if emax - emin < 10.0:
            mid = (emax + emin) / 2.0
            ylo, yhi = mid - 6.0, mid + 6.0

        def X(d):
            return px0 + d / total * (px1 - px0)

        def Y(e):
            return py1 - (e - ylo) / (yhi - ylo) * (py1 - py0)

        # 격자 + 축 눈금
        grid = ui.Path()
        for v in self._nice_ticks(ylo, yhi, 6):
            y = Y(v)
            grid.move_to(px0, y)
            grid.line_to(px1, y)
            lbl = f"{v:g}"
            tw, th = ui.measure_string(lbl, font=font)
            ui.draw_string(lbl, rect=(0, y - th / 2, px0 - 4, th), font=font, color=txt,
                           alignment=ui.ALIGN_RIGHT)
        xt = self._nice_ticks(0.0, total, 4)
        for v in xt:
            x = X(v)
            grid.move_to(x, py0)
            grid.line_to(x, py1)
            lbl = f"{v:g}km"
            tw, th = ui.measure_string(lbl, font=font)
            lx = max(0.0, min(W - tw - 2, x - tw / 2))
            ui.draw_string(lbl, rect=(lx, py1 + 2, tw + 2, th), font=font, color=txt)
        grid.line_width = 0.7
        ui.set_color((1, 1, 1, 0.18))
        grid.stroke()

        # 고도 선 + 아래 채우기
        line = ui.Path()
        line.line_join_style = ui.LINE_JOIN_ROUND
        line.move_to(X(prof[0][0]), Y(prof[0][1]))
        for d, e in prof[1:]:
            line.line_to(X(d), Y(e))
        fill = ui.Path()
        fill.move_to(X(prof[0][0]), py1)
        for d, e in prof:
            fill.line_to(X(d), Y(e))
        fill.line_to(X(prof[-1][0]), py1)
        fill.close()
        ui.set_color((0.89, 0.39, 0.24, 0.38))
        fill.fill()
        line.line_width = 2.4
        ui.set_color("#E8673C")
        line.stroke()

        # 선택 구간 밖은 어둡게, 시작(초록)/끝(빨강) 위치 표시
        s_i, e_i = self._range()
        n = len(prefix)
        if n >= 2 and e_i > s_i:
            xs, xe = X(prefix[s_i]), X(prefix[e_i])
            ui.set_color((0, 0, 0, 0.38))
            if xs > px0:
                ui.Path.rect(px0, py0, xs - px0, py1 - py0).fill()
            if xe < px1:
                ui.Path.rect(xe, py0, px1 - xe, py1 - py0).fill()
            first_i, last_i = (e_i, s_i) if self.reverse_view else (s_i, e_i)
            for idx, color in ((last_i, "#FF3B30"), (first_i, "#28CD41")):
                x = X(prefix[idx])
                e = None
                try:
                    e = float(self.points[idx].get("ele") or "")
                except (TypeError, ValueError):
                    e = self._ele_at_dist(prof, prefix[idx])
                bar = ui.Path()
                bar.move_to(x, py0)
                bar.line_to(x, py1)
                bar.line_width = 1.6
                ui.set_color(color)
                bar.stroke()
                if e is not None:
                    dot = ui.Path.oval(x - 5.5, Y(e) - 5.5, 11, 11)
                    ui.set_color(color)
                    dot.fill()
                    dot.line_width = 1.8
                    ui.set_color("#FFFFFF")
                    dot.stroke()

    def _draw_profile(self):
        x0, y0, W, H = self._profile_rect()
        s_i, e_i = self._range()
        key = (self._track_ver, s_i, e_i, self.reverse_view, round(W), self._no_ctx)
        if key != self._prof_key or self._prof_img is None:
            img = None
            if not self._no_ctx:
                try:
                    with ui.ImageContext(W, H) as ctx:
                        self._paint_profile(W, H)
                        img = ctx.get_image()
                except Exception:
                    img = None
            self._prof_img = img
            self._prof_key = key
        if self._prof_img is not None:
            self._prof_img.draw(x0, y0, W, H)
        else:
            with ui.GState():
                ui.concat_ctm(ui.Transform.translation(x0, y0))
                self._paint_profile(W, H)

    # --- 새로 그린 구간(고도 적용 전)을 그릴 때의 색으로 표시 ---
    def _build_runs(self):
        """연속한 '새로 그린' 포인트 구간 [(시작, 끝, 종류)] — 앞뒤 기존 포인트까지 이어서 표시"""
        runs = []
        pts = self.points
        n = len(pts)
        i = 0
        while i < n:
            kind = pts[i].get("new")
            if not kind:
                i += 1
                continue
            j = i
            while j + 1 < n and pts[j + 1].get("new") == kind:
                j += 1
            runs.append((max(0, i - 1), min(n - 1, j + 1), kind))
            i = j + 1
        return runs

    def _range_path_uncached(self, s, e):
        lo = bisect.bisect_left(self._thin_idx, s)
        hi = bisect.bisect_right(self._thin_idx, e)
        seq = [self._thin_point(s)] + self._thin_pts[lo:hi] + [self._thin_point(e)]
        br = {k - lo + 1 for k in self._thin_breaks if lo <= k < hi}
        W, H = self._thin_wh
        return self._cull_path(seq, W, H, br)

    def _draw_runs(self, snap):
        if self._run_cache_key != self._thin_key:
            self._run_cache = {}
            self._run_cache_key = self._thin_key
        colors = {"draw": "#FF9500", "join": "#FF2D95"}   # 그리기 모드 / 이어 그리기 모드의 선 색과 같음
        with ui.GState():
            k = self._apply_snap_ctm(snap) if snap["img"] is not None else 1.0
            for i, j, kind in self._runs:
                if (i, j) not in self._run_cache:
                    self._run_cache[(i, j)] = self._range_path_uncached(i, j)
                path = self._run_cache[(i, j)]
                if path is None:
                    continue
                path.line_width = 6.0 / k
                ui.set_color("rgba(0, 0, 0, 0.65)")
                path.stroke()
                path.line_width = 3.8 / k
                ui.set_color(colors.get(kind, "#FF9500"))
                path.stroke()

    # --- 현재 위치 ---
    def _locate(self, sender):
        """GPS 로 현재 위치를 한 번 찾아서 그 위치로 이동 (화면은 멈추지 않고 0.3초 간격으로 확인)"""
        self._hide_layer_menu()
        if self._loc_polling:
            return
        try:
            import location
            location.start_updates()
        except Exception:
            self.flash("위치 서비스를 사용할 수 없어요 (위치 권한 확인)", 3.5)
            return
        self._loc_polling = True
        self._loc_tries = 0
        self.flash("현재 위치를 찾는 중…", 6.0)
        ui.delay(self._poll_location, 0.3)

    def _poll_location(self):
        loc = None
        try:
            import location
            loc = location.get_location()
        except Exception:
            loc = None
        self._loc_tries += 1
        has = bool(loc) and loc.get("latitude") is not None and loc.get("longitude") is not None
        acc = None
        if has:
            try:
                acc = float(loc.get("horizontal_accuracy"))
            except (TypeError, ValueError):
                acc = None
            if acc is not None and acc < 0:
                acc = None
        # 정확도 65m 이내면 바로 사용, 아니면 잠시 더 기다렸다가(약 3.6초) 있는 값 사용
        if has and ((acc is not None and acc <= 65) or self._loc_tries >= 12):
            self._finish_locate()
            self.my_loc = (float(loc["latitude"]), float(loc["longitude"]), acc or 0.0)
            self.goto(self.my_loc[0], self.my_loc[1], 16.5)
            txt = f"현재 위치 · 정확도 ±{acc:.0f}m" if acc else "현재 위치"
            self.flash(txt, 2.5)
        elif self._loc_tries >= 40:
            self._finish_locate()
            self.flash("현재 위치를 찾지 못했어요 (위치 권한·GPS 확인)", 3.5)
        else:
            ui.delay(self._poll_location, 0.3)

    def _finish_locate(self):
        self._loc_polling = False
        try:
            import location
            location.stop_updates()
        except Exception:
            pass

    def _hit_my_loc(self, x, y):
        lat, lon, acc = self.my_loc
        mx, my = self._norm_to_screen(*latlon_to_norm(lat, lon))
        return math.hypot(x - mx, y - my) <= 30

    def _draw_my_loc(self):
        lat, lon, acc = self.my_loc
        x, y = self._norm_to_screen(*latlon_to_norm(lat, lon))
        if acc and acc > 0:
            # 정확도 반경(미터)을 화면 길이로: 정규화 1.0 = 지구 둘레 * cos(위도)
            r = acc / (40075016.686 * max(math.cos(math.radians(lat)), 0.05)) * self._scale()
            if r > 14:
                circle = ui.Path.oval(x - r, y - r, 2 * r, 2 * r)
                ui.set_color((0.04, 0.52, 1.0, 0.16))
                circle.fill()
                circle.line_width = 1.2
                ui.set_color((0.04, 0.52, 1.0, 0.55))
                circle.stroke()
        ui.set_color("#FFFFFF")
        ui.Path.oval(x - 9.5, y - 9.5, 19, 19).fill()
        ui.set_color("#0A84FF")
        ui.Path.oval(x - 6.5, y - 6.5, 13, 13).fill()

    # --- 편집: 점 고르기 / 끊긴 곳 잇기 ---
    def _nearest_index(self, x, y, max_px, candidates=None):
        """화면 좌표 (x, y) 에서 max_px 이내에 있는 가장 가까운 경로 포인트 번호 (없으면 None)"""
        s = self._scale()
        cr, sr = math.cos(self.rot), math.sin(self.rot)
        hx, hy = self.width * 0.5, self.height * 0.5
        cx, cy = self.cx, self.cy
        best, best_d = None, max_px * max_px
        pts = self.norm_pts
        for i in (candidates if candidates is not None else range(len(pts))):
            nx, ny = pts[i]
            dx, dy = (nx - cx) * s, (ny - cy) * s
            px = dx * cr - dy * sr + hx
            py = dx * sr + dy * cr + hy
            d = (px - x) ** 2 + (py - y) ** 2
            if d <= best_d:
                best, best_d = i, d
        return best

    def _snap_endpoint(self, x, y):
        """그린 선의 시작/끝을 경로에 붙인다. 끊긴 곳의 끝점을 우선(56px), 아니면 경로 위의 가장 가까운 점(40px)"""
        if self.gaps:
            cand = sorted({k for g in self.gaps for k in g})
            idx = self._nearest_index(x, y, 56, cand)
            if idx is not None:
                return idx
        return self._nearest_index(x, y, 40)

    def _pick_tap(self, x, y):
        idx = self._nearest_index(x, y, 40)
        if idx is None:
            self.flash("경로 위의 점을 탭하세요")
            return
        if len(self._pick) == 1:
            if idx == self._pick[0]:
                self._pick = []
            else:
                lo, hi = sorted((self._pick[0], idx))
                if len(self.norm_pts) - (hi - lo + 1) < 2:
                    self.flash("경로에 점이 2개 이상 남아야 해요 (전체 삭제는 리셋 사용)")
                    self._pick = [idx]
                else:
                    self._pick.append(idx)
        else:
            self._pick = [idx]
        self._refresh_toolbar()
        self.set_needs_display()

    def _commit_join(self, pts):
        if len(pts) < 2:
            return
        length = sum(
            math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
            for i in range(1, len(pts))
        )
        if length < 8:
            return
        a = self._snap_endpoint(*pts[0])
        b = self._snap_endpoint(*pts[-1])
        if a is None or b is None:
            self.flash("끊어진 두 지점(경로 위) 근처에서 시작하고 끝내 주세요")
            return
        if a == b:
            self.flash("시작과 끝이 같은 점이에요")
            return
        simp = simplify_rdp(pts, 1.5)
        inner = []
        for x, y in simp[1:-1]:
            nx, ny = self._screen_to_norm(x, y)
            inner.append(norm_to_latlon(nx, max(0.0, min(1.0, ny))))
        if a > b:
            a, b = b, a
            inner.reverse()
        if self.on_join:
            self.on_join(a, b, inner)

    def _hit_marker(self, x, y):
        lat, lon, name = self.marker
        mx, my = self._norm_to_screen(*latlon_to_norm(lat, lon))
        return abs(x - mx) <= 60 and (my - 44) <= y <= (my + 20)

    # --- 그리기 ---
    def _tile_zoom(self):
        return max(1, min(LAYERS[self.layer]["maxz"], int(math.floor(self.zf + 0.5))))

    def _tile_plan(self, W, H):
        """W x H 크기의 (회전 전) 가상 화면에 필요한 타일 범위와 개수"""
        z = self._tile_zoom()
        n = 2 ** z
        s = self._scale()
        tile_sz = 256.0 * (2.0 ** (self.zf - z))
        ox = (0.0 - self.cx) * s + W * 0.5  # 정규화 x=0 의 (회전 전) 화면 좌표
        oy = (0.0 - self.cy) * s + H * 0.5
        # 회전했을 때 화면 네 모서리가 (회전 전) 지도 평면에서 차지하는 범위
        xs, ys = [], []
        for px, py in ((0, 0), (W, 0), (0, H), (W, H)):
            ux, uy = self._rv(px - W * 0.5, py - H * 0.5, -self.rot)
            xs.append(ux + W * 0.5)
            ys.append(uy + H * 0.5)
        tx_min = max(0, int(math.floor((min(xs) - ox) / tile_sz)))
        tx_max = min(n - 1, int(math.floor((max(xs) - ox) / tile_sz)))
        ty_min = max(0, int(math.floor((min(ys) - oy) / tile_sz)))
        ty_max = min(n - 1, int(math.floor((max(ys) - oy) / tile_sz)))
        count = max(0, tx_max - tx_min + 1) * max(0, ty_max - ty_min + 1)
        return z, tile_sz, ox, oy, (tx_min, tx_max, ty_min, ty_max), count

    def _paint_tiles(self, W, H):
        ui.set_color("#1D2630")
        ui.fill_rect(0, 0, W, H)
        self._tile_stats = (0, 0, 0)

        layer = self.layer
        z, tile_sz, ox, oy, rng, count = self._tile_plan(W, H)
        self._tile_z = z
        if z != self._last_tile_z:
            self._last_tile_z = z
            self.loader.new_generation()  # 이전 줌 레벨의 대기 요청은 버림
        if count == 0 or count > self.MAX_TILES:
            return
        tx_min, tx_max, ty_min, ty_max = rng

        # 저해상도(z-2) 타일을 먼저 요청 -> 선명한 타일이 오기 전에 흐릿한 배경이라도 빨리 보임
        if z - 2 >= 1:
            for cty in range(ty_min >> 2, (ty_max >> 2) + 1):
                for ctx in range(tx_min >> 2, (tx_max >> 2) + 1):
                    ckey = (layer, z - 2, ctx, cty)
                    if self.loader.peek(ckey) is None:
                        self.loader.request(ckey, priority=0)

        cx_s, cy_s = W * 0.5, H * 0.5
        loaded = total = failed = 0
        with ui.GState():
            if self.rot != 0.0:
                # 화면 중심을 축으로 지도(타일)를 회전해서 그린다 (concat 은 나중에 호출한 것이 먼저 적용됨)
                ui.concat_ctm(ui.Transform.translation(W * 0.5, H * 0.5))
                ui.concat_ctm(ui.Transform.rotation(self.rot))
                ui.concat_ctm(ui.Transform.translation(-W * 0.5, -H * 0.5))

            for ty in range(ty_min, ty_max + 1):
                for tx in range(tx_min, tx_max + 1):
                    key = (layer, z, tx, ty)
                    sx0 = ox + tx * tile_sz
                    sy0 = oy + ty * tile_sz
                    total += 1

                    img = self.loader.peek(key)
                    if img is not None:
                        loaded += 1
                        img.draw(sx0, sy0, tile_sz + 0.5, tile_sz + 0.5)
                        continue

                    if self.loader.is_failed(key):
                        failed += 1
                    dist = math.hypot(sx0 + tile_sz * 0.5 - cx_s, sy0 + tile_sz * 0.5 - cy_s)
                    self.loader.request(key, priority=10 + int(dist))

                    ui.set_color("#26323E")
                    ui.fill_rect(sx0, sy0, tile_sz, tile_sz)
                    self._draw_fallback(layer, z, tx, ty, sx0, sy0, tile_sz, W, H)

        self._tile_stats = (loaded, total, failed)
        if self.loader.pending_count() > 0:
            self._kick()

    def _draw_fallback(self, layer, z, tx, ty, sx0, sy0, tile_sz, W, H):
        """선명한 타일이 오기 전까지 이미 받아 둔 저해상도 상위 타일을 확대해서 임시로 보여줌"""
        s = self._scale()
        for d in (1, 2, 3):
            if z - d < 0:
                break
            parent = self.loader.peek((layer, z - d, tx >> d, ty >> d))
            if parent is None:
                continue
            size = 256.0 * (2.0 ** (self.zf - (z - d)))
            px = ((tx >> d) / float(2 ** (z - d)) - self.cx) * s + W * 0.5
            py = ((ty >> d) / float(2 ** (z - d)) - self.cy) * s + H * 0.5
            with ui.GState():
                ui.Path.rect(sx0, sy0, tile_sz, tile_sz).add_clip()
                parent.draw(px, py, size, size)
            return

    # --- 경로: 화면(가상 화면) 좌표로 한 번 변환 + 1px 이하 간격 포인트 제거 ---
    def _compute_thin(self, W, H):
        """현재 보기 상태에서 모든 포인트를 W x H 가상 화면 좌표로 바꾸고, 1px 미만 간격의 포인트는 건너뛴다.
        보기 상태가 같으면 다시 계산하지 않는다 (타일이 도착해 다시 그릴 때, 구간 슬라이더를 움직일 때)."""
        key = (self.cx, self.cy, self.zf, self.rot, W, H, len(self.norm_pts))
        if key == self._thin_key:
            return
        s = self._scale()
        cr, sr = math.cos(self.rot), math.sin(self.rot)
        hx, hy = W * 0.5, H * 0.5
        cx, cy = self.cx, self.cy
        idxs, pts = [], []
        breaks = set()
        gap_to = {g[1] for g in self.gaps}
        lx = ly = None
        n = len(self.norm_pts)
        for i, (nx, ny) in enumerate(self.norm_pts):
            dx, dy = (nx - cx) * s, (ny - cy) * s
            x = dx * cr - dy * sr + hx
            y = dx * sr + dy * cr + hy
            force = i in gap_to
            if lx is None or i == n - 1 or force or abs(x - lx) + abs(y - ly) >= 1.2:
                if force and pts:
                    breaks.add(len(pts))   # 이 포인트 앞은 끊긴 곳: 선으로 잇지 않는다
                idxs.append(i)
                pts.append((x, y))
                lx, ly = x, y
        self._thin_key = key
        self._thin_state = (self.cx, self.cy, self.zf, self.rot)
        self._thin_wh = (W, H)
        self._thin_idx = idxs
        self._thin_pts = pts
        self._thin_breaks = breaks
        self._path_cache = {}

    def _thin_point(self, i):
        """얇게 줄인 목록과 같은 보기 상태(스냅샷)에서의 i번째 포인트의 정확한 좌표"""
        cx, cy, zf, rot = self._thin_state
        W, H = self._thin_wh
        s = 256.0 * (2.0 ** zf)
        nx, ny = self.norm_pts[i]
        rx, ry = self._rv((nx - cx) * s, (ny - cy) * s, rot)
        return rx + W * 0.5, ry + H * 0.5

    @staticmethod
    def _cull_path(pts, W, H, breaks=()):
        """화면 밖 구간은 건너뛰고 보이는 구간만 Path 로 만든다 (스트로크 비용 절감)"""
        pad = 40.0
        path = ui.Path()
        path.line_join_style = ui.LINE_JOIN_ROUND
        path.line_cap_style = ui.LINE_CAP_ROUND
        pen_down = False
        any_seg = False
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            if (i + 1) in breaks:
                pen_down = False
                continue
            if max(x0, x1) < -pad or min(x0, x1) > W + pad or max(y0, y1) < -pad or min(y0, y1) > H + pad:
                pen_down = False
                continue
            if not pen_down:
                path.move_to(x0, y0)
                pen_down = True
            path.line_to(x1, y1)
            any_seg = True
        return path if any_seg else None

    def _paint_full_track(self, W, H):
        if len(self._thin_pts) < 2:
            return
        path = self._cull_path(self._thin_pts, W, H, self._thin_breaks)
        if path is None:
            return
        path.line_width = 4.0
        ui.set_color("rgba(0, 0, 0, 0.55)")
        path.stroke()
        path.line_width = 2.2
        ui.set_color("#E2E8F0")
        path.stroke()

    def _get_range_path(self, s, e):
        """원본 번호 s..e 구간의 경로를 스냅샷 좌표의 Path 로 (구간 선택/삭제 미리보기에 사용, 캐시)"""
        key = (s, e, self._thin_key)
        if key in self._path_cache:
            return self._path_cache[key]
        lo = bisect.bisect_left(self._thin_idx, s)
        hi = bisect.bisect_right(self._thin_idx, e)
        seq = [self._thin_point(s)] + self._thin_pts[lo:hi] + [self._thin_point(e)]
        br = {k - lo + 1 for k in self._thin_breaks if lo <= k < hi}
        W, H = self._thin_wh
        path = self._cull_path(seq, W, H, br)
        if len(self._path_cache) > 8:
            self._path_cache.clear()
        self._path_cache[key] = path
        return path

    # --- 스냅샷(지도+전체경로 이미지) ---
    def _render_snapshot(self):
        w, h = self.width, self.height
        if w <= 0 or h <= 0:
            return
        # 화면 밖 여백까지 미리 그려 둔다 (타일이 너무 많아지면 여백을 줄임)
        mx = my = 0
        for frac in (0.4, 0.2, 0.0):
            mx, my = int(w * frac), int(h * frac)
            if self._tile_plan(w + 2 * mx, h + 2 * my)[5] <= self.MAX_TILES:
                break
        W, H = w + 2 * mx, h + 2 * my
        self._compute_thin(W, H)

        img = None
        if not self._no_ctx:
            try:
                with ui.ImageContext(W, H, 2.0) as ctx:
                    self._paint_tiles(W, H)
                    self._paint_full_track(W, H)
                    img = ctx.get_image()
            except Exception:
                img = None
                self._no_ctx = True
        if img is None:  # 직접 그리는 방식으로 대체: 이 때는 화면 크기로 매번 다시 계산
            W, H, mx, my = w, h, 0, 0
            self._compute_thin(W, H)
            self._paint_tiles(W, H)
            self._paint_full_track(W, H)
        self._snap = {
            "img": img, "cx": self.cx, "cy": self.cy, "zf": self.zf, "rot": self.rot,
            "W": W, "H": H, "w": w, "h": h, "layer": self.layer,
        }
        self._snap_stale = False

    def _snap_changed(self, snap):
        return (
            snap["cx"] != self.cx or snap["cy"] != self.cy or snap["zf"] != self.zf
            or snap["rot"] != self.rot or snap["layer"] != self.layer
            or snap["w"] != self.width or snap["h"] != self.height
        )

    def _apply_snap_ctm(self, snap):
        """스냅샷 좌표 -> 현재 화면 좌표 변환을 그래픽 컨텍스트에 적용하고 확대 배율(k)을 돌려줌.
        p = 화면중심 + R(rot)(c0 - c)*S + R(rot - rot0)(q - 스냅샷중심)*(S/S0)
        (concat 은 나중에 호출한 것이 먼저 적용됨)"""
        s = self._scale()
        k = s / (256.0 * (2.0 ** snap["zf"]))
        tx, ty = self._rv((snap["cx"] - self.cx) * s, (snap["cy"] - self.cy) * s, self.rot)
        ui.concat_ctm(ui.Transform.translation(self.width * 0.5 + tx, self.height * 0.5 + ty))
        ui.concat_ctm(ui.Transform.rotation(self.rot - snap["rot"]))
        ui.concat_ctm(ui.Transform.scale(k, k))
        ui.concat_ctm(ui.Transform.translation(-snap["W"] * 0.5, -snap["H"] * 0.5))
        return k

    def _draw_pill(self, text, x, y, align_right=False, size=11, bg=(0.07, 0.09, 0.12, 0.62)):
        font = ("<System-Bold>", size)
        tw, th = ui.measure_string(text, font=font)
        pw, ph = tw + 14, th + 6
        px = (self.width - x - pw) if align_right else x
        ui.set_color(bg)
        ui.Path.rounded_rect(px, y, pw, ph, ph / 2).fill()
        ui.draw_string(text, rect=(px + 7, y + 3, tw + 2, th), font=font, color="#FFFFFF")

    def _range(self):
        n = len(self.norm_pts)
        s = max(0, min(self.start_idx, n - 1))
        e = max(0, min(self.end_idx, n - 1))
        return s, e

    def _draw_dot(self, idx, color):
        x, y = self._screen_xy(idx)
        dot = ui.Path.oval(x - 6.0, y - 6.0, 12, 12)
        ui.set_color(color)
        dot.fill()
        ui.set_color("#FFFFFF")
        dot.line_width = 1.8
        dot.stroke()

    def _draw_gaps(self):
        """끊긴 곳을 붉은 점선으로 표시 (편집 모드에서는 양 끝에 고리도 표시)"""
        if not self.gaps:
            return
        w, h = self.width, self.height
        for i, j in self.gaps:
            x0, y0 = self._screen_xy(i)
            x1, y1 = self._screen_xy(j)
            if max(x0, x1) < -20 or min(x0, x1) > w + 20 or max(y0, y1) < -20 or min(y0, y1) > h + 20:
                continue
            line = ui.Path()
            line.move_to(x0, y0)
            line.line_to(x1, y1)
            line.line_width = 2.5
            line.set_line_dash([7, 5])
            ui.set_color("#FF3B30")
            line.stroke()
            if self.mode == "edit":
                for x, y in ((x0, y0), (x1, y1)):
                    ring = ui.Path.oval(x - 8, y - 8, 16, 16)
                    ring.line_width = 2.5
                    ui.set_color("#FF3B30")
                    ring.stroke()

    def _draw_pick(self, idx, label):
        x, y = self._screen_xy(idx)
        dot = ui.Path.oval(x - 11, y - 11, 22, 22)
        ui.set_color("#007AFF")
        dot.fill()
        ui.set_color("#FFFFFF")
        dot.line_width = 2.5
        dot.stroke()
        font = ("<System-Bold>", 13)
        tw, th = ui.measure_string(label, font=font)
        ui.draw_string(label, rect=(x - 10, y - th / 2, 20, th), font=font,
                       color="#FFFFFF", alignment=ui.ALIGN_CENTER)

    def _draw_marker(self):
        lat, lon, name = self.marker
        x, y = self._norm_to_screen(*latlon_to_norm(lat, lon))
        dot = ui.Path.oval(x - 8.0, y - 8.0, 16, 16)
        ui.set_color("#FF9F0A")
        dot.fill()
        ui.set_color("#FFFFFF")
        dot.line_width = 3.0
        dot.stroke()
        label = (name[:18] + "…" if len(name) > 18 else name) or "검색 위치"
        font = ("<System-Bold>", 12)
        tw, th = ui.measure_string(label + "  ✕", font=font)
        px = max(4.0, min(self.width - tw - 18.0, x - (tw + 14) / 2))
        ui.set_color((0.07, 0.09, 0.12, 0.78))
        ui.Path.rounded_rect(px, y - 36, tw + 14, th + 8, (th + 8) / 2).fill()
        ui.draw_string(label + "  ✕", rect=(px + 7, y - 32, tw + 2, th), font=font, color="#FFFFFF")

    # --- 원형 나침반 (trekker 와 같은 모양: 링 + 눈금 + 북동남서 + 각도 숫자) ---
    def _dial_image(self, white):
        key = bool(white)
        if key in self._dial_cache:
            return self._dial_cache[key]
        img = None
        try:
            def col(a):
                return (1, 1, 1, a) if white else (0, 0, 0, a)

            size, c0 = 256.0, 128.0
            with ui.ImageContext(size, size) as ctx:
                # 읽기 쉽도록 링 안쪽에 반대 색의 옅은 바탕
                ui.set_color((0, 0, 0, 0.20) if white else (1, 1, 1, 0.28))
                ui.Path.oval(c0 - 115, c0 - 115, 230, 230).fill()
                ring = ui.Path.oval(c0 - 115, c0 - 115, 230, 230)
                ring.line_width = 2.0
                ui.set_color(col(0.9))
                ring.stroke()
                hub = ui.Path.oval(c0 - 16, c0 - 16, 32, 32)
                ui.set_color(col(0.12))
                hub.fill()
                hub.line_width = 1.2
                ui.set_color(col(0.8))
                hub.stroke()
                cross = ui.Path()
                cross.move_to(c0, c0 - 16)
                cross.line_to(c0, c0 + 16)
                cross.move_to(c0 - 16, c0)
                cross.line_to(c0 + 16, c0)
                cross.line_width = 1.2
                cross.stroke()
                minor, major = ui.Path(), ui.Path()
                for deg in range(0, 360, 6):
                    rad = math.radians(deg)
                    r_in = 99 if deg % 30 == 0 else 105
                    p = major if deg % 30 == 0 else minor
                    p.move_to(c0 + 115 * math.sin(rad), c0 - 115 * math.cos(rad))
                    p.line_to(c0 + r_in * math.sin(rad), c0 - r_in * math.cos(rad))
                minor.line_width = 1.2
                major.line_width = 2.0
                ui.set_color(col(0.9))
                minor.stroke()
                major.stroke()

                def label(text, deg, radius, size_pt):
                    rad = math.radians(deg)
                    x, y = c0 + radius * math.sin(rad), c0 - radius * math.cos(rad)
                    font = ("<System-Bold>", size_pt)
                    tw, th = ui.measure_string(text, font=font)
                    ui.draw_string(text, rect=(x - 40, y - th / 2, 80, th), font=font,
                                   color=col(0.95), alignment=ui.ALIGN_CENTER)

                for text, deg in (("북", 0), ("동", 90), ("남", 180), ("서", 270)):
                    label(text, deg, 80, 28)
                for deg in range(0, 360, 30):
                    if deg in (90, 180, 270):
                        continue
                    label(str(deg), deg, 56 if deg == 0 else 76, 16 if deg == 0 else 15)
                img = ctx.get_image()
        except Exception:
            img = None
        self._dial_cache[key] = img
        return img

    def _draw_dial(self):
        img = self._dial_image(self.layer in ("esri", "vworld_sat"))  # 위성 지도에서는 흰색
        if img is None:
            return
        sc = min(1.0, min(self.width, self.height) * 0.85 / 256.0)
        with ui.GState():
            ui.concat_ctm(ui.Transform.translation(self.width * 0.5, self.height * 0.5))
            ui.concat_ctm(ui.Transform.rotation(self.rot))   # 북쪽 표시가 지도와 함께 돈다
            ui.concat_ctm(ui.Transform.scale(sc, sc))
            img.draw(-128, -128, 256, 256)

    def draw(self):
        w, h = self.width, self.height
        ui.set_color("#1D2630")
        ui.fill_rect(0, 0, w, h)

        # 터치가 0.6초 넘게 없으면(끝 이벤트가 사라진 경우 포함) 이동 중이 아닌 것으로 보고 지도 이미지를 새로 만든다
        interacting = self._interacting and (time.time() - self._last_touch_t) < 0.6
        snap = self._snap
        if self._no_ctx or snap is None or (
            not interacting and (self._snap_stale or self._snap_changed(snap))
        ):
            self._render_snapshot()   # 이동·회전이 끝났거나 타일이 도착했을 때만 다시 만든다
            snap = self._snap
        if snap is None:
            return

        # 미리 그려 둔 지도+전체경로 이미지를 변환만 해서 그린다 (이동·회전·확대 중에도 한 장만 그림)
        k = 1.0
        if snap["img"] is not None:
            with ui.GState():
                self._apply_snap_ctm(snap)
                snap["img"].draw(0, 0, snap["W"], snap["H"])

        if len(self.norm_pts) >= 2:
            s_i, e_i = self._range()
            if e_i > s_i:
                sel = self._get_range_path(s_i, e_i)
                if sel is not None:
                    with ui.GState():
                        k = self._apply_snap_ctm(snap) if snap["img"] is not None else 1.0
                        sel.line_width = 6.0 / k
                        ui.set_color("rgba(0, 0, 0, 0.65)")
                        sel.stroke()
                        sel.line_width = 3.8 / k
                        ui.set_color("#00E5FF")
                        sel.stroke()
            if self._runs and len(self.norm_pts) == len(self.points):
                self._draw_runs(snap)       # 고도 적용 전 새 구간: 그릴 때의 색(주황/분홍)
            if len(self._pick) == 2 and self.edit_sub == "delete":
                # 삭제될 구간을 빨간색으로 미리 보여줌
                pa, pb = sorted(self._pick)
                prev = self._get_range_path(pa, pb)
                if prev is not None:
                    with ui.GState():
                        k = self._apply_snap_ctm(snap) if snap["img"] is not None else 1.0
                        prev.line_width = 7.0 / k
                        ui.set_color("rgba(255, 255, 255, 0.85)")
                        prev.stroke()
                        prev.line_width = 4.5 / k
                        ui.set_color("#FF3B30")
                        prev.stroke()
            self._draw_gaps()
            if self.mode == "draw":
                self._draw_attach_hints()
            # 저장되는 방향 기준: 시작=초록, 끝=빨강 (역방향이면 서로 바뀜)
            first_pt, last_pt = (e_i, s_i) if self.reverse_view else (s_i, e_i)
            self._draw_dot(last_pt, "#FF3B30")
            self._draw_dot(first_pt, "#28CD41")
            for n, idx in enumerate(self._pick):
                self._draw_pick(idx, str(n + 1))

        if self.marker:
            self._draw_marker()
        if self.my_loc:
            self._draw_my_loc()
        prof_vis = self._profile_visible()
        if prof_vis:
            self._draw_profile()

        # 지금 그리고 있는 선
        if len(self._live) >= 2:
            if self._live_path is None or self._live_path_n != len(self._live):
                self._live_path = ui.Path()
                self._live_path.line_join_style = ui.LINE_JOIN_ROUND
                self._live_path.line_cap_style = ui.LINE_CAP_ROUND
                self._live_path.move_to(*self._live[0])
                for x, y in self._live[1:]:
                    self._live_path.line_to(x, y)
                self._live_path_n = len(self._live)
            live = self._live_path
            live.line_width = 6.0
            ui.set_color("rgba(0, 0, 0, 0.6)")
            live.stroke()
            live.line_width = 3.5
            ui.set_color("#FF2D95" if self.mode == "edit" else "#FF9500")
            live.stroke()

        # 원형 나침반 (회전할 때)
        vis = self._compass_visible()
        self._compass_drawn = vis
        if vis:
            self._draw_dial()

        # 지도 상태 (지도 위에 작게 표시)
        info = LAYERS[self.layer]
        loaded, total, failed = self._tile_stats
        z = self._tile_z or 0
        base = f"{info['name']} · Z{z}"
        vw_err = self.loader.vworld_error if self.layer.startswith("vworld") else ""
        if vw_err:
            text = f"국토부 지도 오류: {vw_err}"
        elif total == 0:
            text = f"{base} · 타일 과다" if z else info["name"]
        elif loaded >= total:
            text = base
        elif failed and self.loader.pending_count() == 0:
            text = f"{base} · 일부 실패 (탭하여 재시도)"
        else:
            text = f"{base} · 불러오는 중 {loaded}/{total}"
        self._draw_pill(text, 8, 40)
        hint = None
        if self.mode == "draw":
            hint = ("✏️ 양끝 원 안에서 시작·끝내면 이어져요" if len(self.norm_pts) >= 2
                    else "✏️ 그리기 · 두 손가락으로 이동·확대·회전")
        elif self.mode == "edit" and self.edit_sub == "delete":
            hint = ("✂️ 지울 구간의 시작 지점을 탭하세요", "✂️ 끝 지점을 탭하세요",
                    "✂️ 고른 두 점 포함해서 삭제돼요 · 아래 버튼으로 확정")[min(len(self._pick), 2)]
        elif self.mode == "edit":
            hint = "🔗 끊어진 한쪽 끝에서 다른 쪽 끝까지 그리세요"
            if self.gaps:
                hint += f" (끊긴 곳 {len(self.gaps)})"
        base_y = 66.0 if not prof_vis else 64.0 + self.PROF_H + 6.0   # 고도 그래프 아래로 밀어냄
        if hint:
            self._draw_pill(hint, 8, base_y)
        flash = self._flash_visible()
        self._flash_drawn = flash
        if flash:
            self._draw_pill(self._flash_text, 8, base_y + (26 if hint else 0),
                            bg=(0.75, 0.15, 0.12, 0.85))
        if self.mode is None and not self.norm_pts and not self.marker:
            self._draw_pill("GPX를 불러오거나 ✏️로 직접 그려 보세요", 8, self.height - 24)
        self._draw_pill(info["attrib"], 8, self.height - 24, align_right=True, size=9)


class LegendView(ui.View):
    """색이 실제 지도와 같은 범례 (점/선 색을 직접 그림)"""

    ITEMS = (
        ("dot", "#28CD41", "시작"),
        ("dot", "#FF3B30", "끝"),
        ("line", "#00E5FF", "선택 구간"),
        ("line", "#A0AEC0", "전체"),
    )

    def __init__(self):
        super().__init__(bg_color="clear")

    def draw(self):
        font = ("<System>", 12)
        cy = self.height / 2.0
        x = 2.0
        for kind, color, text in self.ITEMS:
            ui.set_color(color)
            if kind == "dot":
                ui.Path.oval(x, cy - 5, 10, 10).fill()
                x += 15
            else:
                ui.Path.rounded_rect(x, cy - 2, 18, 4, 2).fill()
                x += 23
            tw, th = ui.measure_string(text, font=font)
            ui.draw_string(text, rect=(x, cy - th / 2, tw + 2, th), font=font, color="#4A5568")
            x += tw + 14


# ---------------------------------------------------------------------------
# 메인 화면
# ---------------------------------------------------------------------------

def make_locate_icon(size=24, color="white", line_w=2.0):
    """현재 위치 버튼 아이콘: 동그라미 + 중심점 + 십자 눈금"""
    s = size / 24.0
    c = size / 2.0
    with ui.ImageContext(size, size) as ctx:
        ui.set_color(color)
        ring = ui.Path.oval(c - 6.5 * s, c - 6.5 * s, 13 * s, 13 * s)
        ring.line_width = line_w * s
        ring.stroke()
        ui.Path.oval(c - 2.6 * s, c - 2.6 * s, 5.2 * s, 5.2 * s).fill()
        ticks = ui.Path()
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            ticks.move_to(c + dx * 8.5 * s, c + dy * 8.5 * s)
            ticks.line_to(c + dx * 11.5 * s, c + dy * 11.5 * s)
        ticks.line_width = line_w * s
        ticks.line_cap_style = ui.LINE_CAP_ROUND
        ticks.stroke()
        img = ctx.get_image()
    return img.with_rendering_mode(ui.RENDERING_MODE_ORIGINAL)


def make_profile_icon(size=24, color="white"):
    """고도(산 모양) 아이콘"""
    s = size / 24.0
    with ui.ImageContext(size, size) as ctx:
        ui.set_color(color)
        p = ui.Path()
        p.move_to(2.5 * s, 19 * s)
        p.line_to(2.5 * s, 14 * s)
        p.line_to(7 * s, 8.5 * s)
        p.line_to(10.5 * s, 13 * s)
        p.line_to(15 * s, 5 * s)
        p.line_to(21.5 * s, 14 * s)
        p.line_to(21.5 * s, 19 * s)
        p.close()
        p.fill()
        ui.Path.rect(2.5 * s, 20.5 * s, 19 * s, 1.6 * s).fill()
        img = ctx.get_image()
    return img.with_rendering_mode(ui.RENDERING_MODE_ORIGINAL)


def make_search_icon(size=40, color='white', line_w=4.5):
    """돋보기(원 + 손잡이) 아이콘을 직접 그려 이미지로 만든다. 선이 굵고 둥근 끝 모양, 색은 흰색."""
    with ui.ImageContext(size, size) as ctx:
        ui.set_color(color)
        r = size * 0.30                              # 렌즈 반지름
        cx = cy = size * 0.42                        # 렌즈 중심 (왼쪽 위쪽으로 치우치게)
        ring = ui.Path.oval(cx - r, cy - r, 2 * r, 2 * r)
        ring.line_width = line_w
        ring.stroke()
        a = math.pi / 4                              # 손잡이는 오른쪽 아래 45도 방향
        handle = ui.Path()
        handle.move_to(cx + (r + line_w * 0.3) * math.cos(a), cy + (r + line_w * 0.3) * math.sin(a))
        handle.line_to(size * 0.92, size * 0.92)
        handle.line_width = line_w
        try:
            handle.line_cap_style = ui.LINE_CAP_ROUND
        except Exception:
            pass
        handle.stroke()
        img = ctx.get_image()
    try:
        img = img.with_rendering_mode(ui.RENDERING_MODE_ORIGINAL)    # 버튼 색으로 덧칠되지 않고 그린 색(흰색) 그대로 보이게
    except Exception:
        pass
    return img

def _http_json(url, timeout=4):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))

def _parse_vworld_items(items, kind):
    """VWorld 검색 결과(items)를 {title, parcel, zip, lat, lon} 목록으로 바꾼다. 항목 구조가 조금 달라도 읽을 수 있게 느슨하게 처리."""
    out = []
    for it in items or []:
        try:
            pt = it.get('point') or {}
            lon, lat = float(pt.get('x')), float(pt.get('y'))
            ad = it.get('address') if isinstance(it.get('address'), dict) else it
            road = (ad.get('road') or '').strip()
            parcel = (ad.get('parcel') or '').strip()
            zipc = str(ad.get('zipcode') or '').strip()
            bld = (ad.get('bldnm') or '').strip()
            if kind == 'place':
                title = (it.get('title') or '').strip() or road or parcel
                sub = road or parcel
            else:
                title = road or parcel or (it.get('title') or '').strip()
                if bld and bld not in title:
                    title += ' (%s)' % bld
                sub = parcel
            if title:
                out.append({'title': title, 'parcel': sub if sub != title else '', 'zip': zipc, 'lat': lat, 'lon': lon})
        except Exception:
            continue
    return out

def _parse_nominatim(data):
    out = []
    for it in data or []:
        try:
            lat, lon = float(it['lat']), float(it['lon'])
            disp = (it.get('display_name') or '').strip()
            name = (it.get('name') or '').strip() or (disp.split(',')[0].strip() if disp else '')
            addr = it.get('address') or {}
            out.append({'title': name or disp, 'parcel': disp, 'zip': str(addr.get('postcode') or ''), 'lat': lat, 'lon': lon})
        except Exception:
            continue
    return out

def search_places(query, limit=10):
    """주소·건물·장소 이름으로 위치를 검색한다 (인터넷 사용). VWorld 키가 있으면 VWorld(도로명→지번→장소 순), 없거나 결과가 없으면 OpenStreetMap(Nominatim).
    모든 요청이 네트워크 오류로 실패하면 RuntimeError, 결과가 없으면 빈 목록을 돌려준다."""
    q = (query or '').strip()
    out, seen, net_fail, tried = [], set(), 0, 0

    def add(items):
        for r in items:
            k = (round(r['lat'], 5), round(r['lon'], 5), r['title'])
            if k not in seen and len(out) < limit:
                seen.add(k)
                out.append(r)

    if VWORLD_KEY:
        for typ, cat in (('address', 'road'), ('address', 'parcel'), ('place', None)):
            if len(out) >= limit:
                break
            params = {'service': 'search', 'request': 'search', 'version': '2.0', 'crs': 'EPSG:4326', 'size': str(limit), 'page': '1',
                      'query': q, 'type': typ, 'format': 'json', 'errorformat': 'json', 'key': VWORLD_KEY}
            if cat:
                params['category'] = cat
            tried += 1
            try:
                data = _http_json('https://api.vworld.kr/req/search?' + urllib.parse.urlencode(params))
            except Exception:
                net_fail += 1
                break                       # 연결이 안 되면 같은 서비스로 더 시도하지 않음 (기다리는 시간을 줄임)
            resp = data.get('response') or {}
            if resp.get('status') == 'OK':
                add(_parse_vworld_items((resp.get('result') or {}).get('items'), typ))
    if not out:
        params = {'format': 'jsonv2', 'q': q, 'limit': str(limit), 'accept-language': 'ko', 'addressdetails': '1'}
        tried += 1
        try:
            add(_parse_nominatim(_http_json('https://nominatim.openstreetmap.org/search?' + urllib.parse.urlencode(params))))
        except Exception:
            net_fail += 1
    if not out and tried and net_fail >= tried:
        raise RuntimeError('network')
    return out


class SearchSheet(ui.View):
    """위치 검색 시트: 검색어를 넣어 인터넷으로 검색하고, 결과 목록에서 '선택'하면 그 위치를 돌려준다."""
    FS = 20
    ROW_H = 112

    def __init__(self):
        super().__init__()
        self.name = '위치 검색'
        self.background_color = 'white'
        self.choice = None
        self.results = []
        self.box = ui.View(background_color='#f2f3f5', corner_radius=10, border_width=1.5, border_color='#8e8e93')
        self.tf = ui.TextField(placeholder='주소·건물·장소 이름', font=('<System>', self.FS), text_color='black')
        self.tf.bordered = False
        self.tf.delegate = self
        try:
            self.tf.autocorrection_type = False
            self.tf.spellchecking_type = False
            self.tf.autocapitalization_type = ui.AUTOCAPITALIZE_NONE
            self.tf.clear_button_mode = 'while_editing'
            self.tf.return_key_type = ui.RETURN_SEARCH
        except Exception:
            pass
        self.box.add_subview(self.tf)
        self.btn = ui.Button(title='검색', font=('<System-Bold>', 18), background_color='#34c759', tint_color='black', corner_radius=10)
        self.btn.action = self._do_search
        self.msg = ui.Label(text='주소, 건물, 장소 이름을 입력하고 검색하세요.\n예) 판교로 227번길, 북한산 백운대',
                            font=('<System>', 15), text_color='#8e8e93', number_of_lines=0, alignment=ui.ALIGN_CENTER)
        self.scroll = ui.ScrollView(background_color='white')
        self.scroll.hidden = True
        for v in (self.box, self.btn, self.msg, self.scroll):
            self.add_subview(v)
        self.left_button_items = [ui.ButtonItem(title='닫기', action=self._close)]

    def layout(self):
        w, h = self.width, self.height
        pad = 16
        bw = 84
        self.box.frame = (pad, 12, w - 3 * pad - bw, 48)
        self.tf.frame = (10, 0, self.box.width - 20, 48)
        self.btn.frame = (w - pad - bw, 12, bw, 48)
        self.msg.frame = (pad, 84, w - 2 * pad, 80)
        self.scroll.frame = (0, 72, w, max(0, h - 72))
        self._layout_rows()

    def _layout_rows(self):
        w, pad = self.width, 16
        for i, (row, t, p, z, b, ln) in enumerate(getattr(self, '_rows', [])):
            row.frame = (0, i * self.ROW_H, w, self.ROW_H)
            t.frame = (pad, 8, w - pad - 100, 46)
            p.frame = (pad, 56, w - pad - 100, 22)
            z.frame = (pad, 80, w - pad - 100, 22)
            b.frame = (w - pad - 72, 14, 72, 40)
            ln.frame = (pad, self.ROW_H - 1, w - 2 * pad, 1)
        self.scroll.content_size = (w, len(getattr(self, '_rows', [])) * self.ROW_H + 20)

    def _clear_rows(self):
        for r in getattr(self, '_rows', []):
            try:
                self.scroll.remove_subview(r[0])
            except Exception:
                pass
        self._rows = []

    def _render(self):
        self._clear_rows()
        for i, r in enumerate(self.results):
            row = ui.View(background_color='white')
            t = ui.Label(text=r['title'], font=('<System-Bold>', 17), text_color='black', number_of_lines=2)
            p = ui.Label(text=('지번 ' + r['parcel']) if r['parcel'] else '', font=('<System>', 14), text_color='#8e8e93', number_of_lines=1)
            z = ui.Label(text=('우편번호 ' + r['zip']) if r['zip'] else '', font=('<System>', 14), text_color='#8e8e93', number_of_lines=1)
            b = ui.Button(title='선택', font=('<System-Bold>', 16), background_color='#e8f8ec', tint_color='#1c8c3a', corner_radius=6)
            b.name = str(i)
            b.action = self._pick
            ln = ui.View(background_color='#e5e5ea')
            for v in (t, p, z, b, ln):
                row.add_subview(v)
            self.scroll.add_subview(row)
            self._rows.append((row, t, p, z, b, ln))
        self.scroll.hidden = not self.results
        self.msg.hidden = bool(self.results)
        self._layout_rows()

    def _set_msg(self, text):
        self._clear_rows()
        self.results = []
        self.scroll.hidden = True
        self.msg.hidden = False
        self.msg.text = text

    def _do_search(self, sender=None):
        q = (self.tf.text or '').strip()
        if len(q) < 2:
            self._set_msg('검색어를 두 글자 이상 입력해 주세요.')
            return
        try:
            self.tf.end_editing()
        except Exception:
            pass
        try:
            console.show_activity()
        except Exception:
            pass
        res, err = [], None
        try:
            res = search_places(q)
        except RuntimeError:
            err = '인터넷에 연결할 수 없어 검색하지 못했어요.\n연결을 확인한 뒤 다시 시도해 주세요.'
        except Exception as e:
            err = '검색 중 오류가 났어요.'
            pass
        finally:
            try:
                console.hide_activity()
            except Exception:
                pass
        if err:
            self._set_msg(err)
        elif not res:
            self._set_msg('검색 결과가 없어요.\n다른 주소나 이름으로 검색해 보세요.')
        else:
            self.results = res
            self._render()

    def _pick(self, sender):
        try:
            self.choice = self.results[int(sender.name)]
        except Exception:
            self.choice = None
        self.close()

    def _close(self, sender):
        self.close()

    def textfield_should_return(self, textfield):
        self._do_search()
        return True

    @classmethod
    def ask(cls):
        v = cls()
        v.present('sheet')
        try:
            v.tf.begin_editing()
        except Exception:
            pass
        v.wait_modal()
        return v.choice


class _FieldDelegate:
    """숫자 입력칸: 입력 중에는 즉시 반영, 입력이 끝나면 값을 정리(범위 보정/시작·끝 교정)"""

    def __init__(self, owner, live=False, commit=False):
        self.owner = owner
        self.live = live
        self.commit = commit

    def textfield_did_change(self, textfield):
        if self.live:
            self.owner.apply_index_fields(commit=False)

    def textfield_did_end_editing(self, textfield):
        if self.commit:
            self.owner.apply_index_fields(commit=True)

    def textfield_should_return(self, textfield):
        textfield.end_editing()
        return True


class GPXTrimmerView(ui.View):
    PAD = 12

    def __init__(self):
        super().__init__(frame=(0, 0, 390, 844), bg_color="#F4F6F9")
        self.name = "GPX 구간 자르기"
        self.gpx_data = None
        self._last_range = None
        self._reverse = False
        self._history = []            # 편집 되돌리기용 (이전 gpx_data 보관)
        self._file_name = ""
        self._panel_h = 84
        self._build_ui()
        self._set_loaded(False)

    # --- 위젯 생성 도우미 ---
    def _make_label(self, text, font_size=13, bold=False, color="#222222", lines=1, align=None):
        lbl = ui.Label()
        lbl.text = text
        lbl.font = ("<System-Bold>" if bold else "<System>", font_size)
        lbl.text_color = color
        lbl.number_of_lines = lines
        if align is not None:
            lbl.alignment = align
        self.add_subview(lbl)
        return lbl

    def _make_button(self, title, action, bg_color="#007AFF", font_size=15):
        btn = ui.Button()
        btn.title = title
        btn.font = ("<System-Bold>", font_size)
        btn.background_color = bg_color
        btn.tint_color = "#FFFFFF"
        btn.corner_radius = 10
        btn.action = action
        self.add_subview(btn)
        return btn

    def _make_index_field(self):
        tf = ui.TextField()
        tf.keyboard_type = getattr(ui, "KEYBOARD_NUMBERS", ui.KEYBOARD_NUMBER_PAD)  # 완료(return) 키가 있는 숫자 키보드
        tf.bordered = True
        tf.font = ("<System>", 14)
        tf.alignment = ui.ALIGN_RIGHT
        tf.text = "0"
        tf.delegate = _FieldDelegate(self, live=True, commit=True)
        self.add_subview(tf)
        return tf

    def _build_ui(self):
        # 상단: 불러오기 + 파일 정보
        self.reset_btn = self._make_button("리셋", self.on_reset, "#FFFFFF", 14)
        self.reset_btn.tint_color = "#FF3B30"
        self.reset_btn.border_color = "#FF3B30"
        self.reset_btn.border_width = 1.5
        self.load_btn = self._make_button("로드", self.load_gpx, "#007AFF", 14)
        self.search_btn = ui.Button()
        self.search_btn.background_color = "#FFFFFF"
        self.search_btn.border_color = "#007AFF"
        self.search_btn.border_width = 1.5
        self.search_btn.corner_radius = 10
        try:
            self.search_btn.image = make_search_icon(24, "#007AFF", 2.8)
        except Exception:
            self.search_btn.title = "🔍"
            self.search_btn.font = ("<System>", 20)
        self.search_btn.action = self.on_search
        self.add_subview(self.search_btn)
        self.file_lbl = self._make_label(
            "GPX 파일을 불러오세요", font_size=12, bold=True, color="#333333", lines=2
        )
        self.file_btn = ui.Button()          # 파일명 위에 겹친 투명 버튼: 탭하면 경로 전체 보기
        self.file_btn.action = self.on_file_tap
        self.add_subview(self.file_btn)

        # 가운데: 지도 (가장 큰 영역) + 범례
        self.track_canvas = TrackCanvasView((0, 0, 100, 100))
        self.track_canvas.on_stroke = self.on_draw_stroke
        self.track_canvas.on_undo = self.undo_edit
        self.track_canvas.on_clear = self.clear_drawn
        self.track_canvas.on_delete_range = self.delete_between
        self.track_canvas.on_join = self.join_gap
        self.track_canvas.on_elevation = self.fill_elevation
        self.track_canvas.on_vworld_setup = self.on_vworld_setup
        self.add_subview(self.track_canvas)
        self.legend = LegendView()
        self.add_subview(self.legend)

        # 하단 컨트롤 카드 (엄지 손이 닿는 아래쪽에 배치)
        self.panel = ui.View(bg_color="#FFFFFF")
        self.panel.corner_radius = 12
        self.panel.border_color = "#DCE1E7"
        self.panel.border_width = 1
        self.add_subview(self.panel)

        self.start_lbl = self._make_label("시작", 14, True)
        self.start_pct_lbl = self._make_label("0%", 13, color="#005BB5")
        self.start_hash_lbl = self._make_label("#", 13, color="#666666", align=ui.ALIGN_RIGHT)
        self.start_idx_field = self._make_index_field()
        self.start_slider = ui.Slider()
        self.start_slider.value = 0.0
        self.start_slider.action = self.on_slider_change
        self.add_subview(self.start_slider)

        self.end_lbl = self._make_label("끝", 14, True)
        self.end_pct_lbl = self._make_label("100%", 13, color="#005BB5")
        self.end_hash_lbl = self._make_label("#", 13, color="#666666", align=ui.ALIGN_RIGHT)
        self.end_idx_field = self._make_index_field()
        self.end_slider = ui.Slider()
        self.end_slider.value = 1.0
        self.end_slider.action = self.on_slider_change
        self.add_subview(self.end_slider)

        # %, # 표시는 숨김 (값 갱신 코드는 그대로 동작)
        for lbl in (self.start_pct_lbl, self.end_pct_lbl, self.start_hash_lbl, self.end_hash_lbl):
            lbl.hidden = True

        self.name_lbl = self._make_label("파일명", 13, True)
        self.name_field = ui.TextField()
        self.name_field.bordered = True
        self.name_field.font = ("<System>", 14)
        self.name_field.placeholder = "route_trimmed"
        self.name_field.clear_button_mode = "while_editing"
        self.name_field.delegate = _FieldDelegate(self)
        self.add_subview(self.name_field)

        self.rev_lbl = self._make_label(
            "역방향 저장", 13, True, "#222222", lines=1
        )
        self.rev_switch = ui.Switch()
        self.rev_switch.value = False
        self.rev_switch.action = self.on_reverse_toggle
        self.add_subview(self.rev_switch)

        self.save_btn = self._make_button("저장", self.save_gpx, "#28A745", 14)   # 맨 위 줄: 리셋·로드 옆

    def _set_loaded(self, loaded):
        """파일을 불러오기 전에는 조작할 수 없게 막는다"""
        for w in (self.start_slider, self.end_slider, self.save_btn,
                  self.start_idx_field, self.end_idx_field):
            try:
                w.enabled = loaded
            except Exception:
                pass
        self.save_btn.background_color = "#28A745" if loaded else "#A0AEC0"

    # --- 레이아웃 ---
    def layout(self):
        pad = self.PAD
        w = max(self.width - pad * 2, 100)
        H = self.height
        bottom = 14

        # 컨트롤 카드 높이 계산 (아래에서부터 쌓음)
        panel_h = self._panel_h
        panel_y = H - bottom - panel_h
        legend_h = 20
        legend_y = panel_y - 4 - legend_h

        # 상단 헤더
        y = 8
        self.reset_btn.frame = (pad, y, 48, 40)
        self.load_btn.frame = (pad + 53, y, 48, 40)
        self.save_btn.frame = (pad + 106, y, 48, 40)
        self.search_btn.frame = (pad + 159, y, 44, 40)
        self.file_lbl.frame = (pad + 209, y, w - 209, 40)
        self.file_btn.frame = self.file_lbl.frame
        y += 46

        # 파일명 / 역방향: 키보드에 가려지지 않도록 지도 위쪽에 배치
        sw_x = pad + w - 51
        rev_x = sw_x - 4 - 74
        self.name_lbl.frame = (pad, y, 44, 32)
        self.name_field.frame = (pad + 46, y, max(60, rev_x - 6 - (pad + 46)), 32)
        self.rev_lbl.frame = (rev_x, y, 74, 32)
        self.rev_switch.frame = (sw_x, y, 51, 31)
        y += 38

        # 지도: 남는 공간 전부 사용
        canvas_h = max(140, legend_y - 4 - y)
        self.track_canvas.frame = (pad, y, w, canvas_h)
        self.legend.frame = (pad, legend_y, w, legend_h)

        # 컨트롤 카드
        self.panel.frame = (pad, panel_y, w, panel_h)
        ix = pad + 10
        iw = w - 20
        cy = panel_y + 8

        # 한 줄에: [시작/끝 라벨] [슬라이더 ........] [인덱스 입력칸]
        field_w = 64
        row_h = 34
        for lbl, field, slider in (
            (self.start_lbl, self.start_idx_field, self.start_slider),
            (self.end_lbl, self.end_idx_field, self.end_slider),
        ):
            lbl.frame = (ix, cy, 34, row_h)
            slider.frame = (ix + 38, cy + 4, max(60, iw - 38 - field_w - 8), 26)
            field.frame = (ix + iw - field_w, cy + 3, field_w, 28)
            cy += row_h


    # --- 인덱스/요약 ---
    def _get_indices(self):
        if not self.gpx_data or not self.gpx_data["points"]:
            return 0, 0
        max_idx = len(self.gpx_data["points"]) - 1
        s_idx = int(round(self.start_slider.value * max_idx))
        e_idx = int(round(self.end_slider.value * max_idx))
        s_idx = max(0, min(s_idx, max_idx))
        e_idx = max(0, min(e_idx, max_idx))
        if s_idx > e_idx:
            s_idx, e_idx = e_idx, s_idx
        return s_idx, e_idx

    def _fmt_time(self, iso_str):
        if not iso_str:
            return ""
        if "T" in iso_str:
            return iso_str.split("T", 1)[1].rstrip("Z")
        return iso_str

    def _refresh_summary(self, sync_fields=True):
        if not self.gpx_data or not self.gpx_data["points"]:
            return
        pts = self.gpx_data["points"]
        max_idx = len(pts) - 1
        s_idx, e_idx = self._get_indices()

        if (s_idx, e_idx) == self._last_range and not sync_fields:
            return
        self._last_range = (s_idx, e_idx)

        s_pct = int(round((s_idx / max_idx) * 100)) if max_idx > 0 else 0
        e_pct = int(round((e_idx / max_idx) * 100)) if max_idx > 0 else 100

        self.start_pct_lbl.text = f"{s_pct}%"
        self.end_pct_lbl.text = f"{e_pct}%"
        if sync_fields:
            self.start_idx_field.text = str(s_idx)
            self.end_idx_field.text = str(e_idx)

        self.track_canvas.set_range(s_idx, e_idx)

    def on_slider_change(self, sender):
        if not self.gpx_data or not self.gpx_data["points"]:
            return
        if self.start_slider.value > self.end_slider.value:
            if sender is self.start_slider:
                self.end_slider.value = self.start_slider.value
            else:
                self.start_slider.value = self.end_slider.value
        self._refresh_summary(sync_fields=False)
        # 슬라이더를 움직이는 동안에도 입력칸 숫자가 따라가도록 (바뀐 경우에만 갱신)
        s_idx, e_idx = self._get_indices()
        if self.start_idx_field.text != str(s_idx):
            self.start_idx_field.text = str(s_idx)
        if self.end_idx_field.text != str(e_idx):
            self.end_idx_field.text = str(e_idx)

    def apply_index_fields(self, commit):
        """숫자 입력칸 -> 슬라이더 반영.
        입력 중(commit=False)에는 유효하고 start<=end 일 때만 반영하고 입력칸은 건드리지 않는다.
        입력이 끝나면(commit=True) 범위를 보정하고 start>end 이면 서로 바꾼다."""
        if not self.gpx_data or not self.gpx_data["points"]:
            return
        max_idx = len(self.gpx_data["points"]) - 1
        try:
            s_idx = max(0, min(int(self.start_idx_field.text), max_idx))
            e_idx = max(0, min(int(self.end_idx_field.text), max_idx))
        except ValueError:
            if commit:
                self._last_range = None
                self._refresh_summary(sync_fields=True)
            return
        if s_idx > e_idx:
            if not commit:
                return
            s_idx, e_idx = e_idx, s_idx
        self.start_slider.value = (s_idx / max_idx) if max_idx > 0 else 0.0
        self.end_slider.value = (e_idx / max_idx) if max_idx > 0 else 1.0
        self._last_range = None
        self._refresh_summary(sync_fields=commit)

    # --- 손으로 그린 경로 ---
    def _confirm(self, title, message, ok="계속"):
        try:
            dialogs.alert(title, message, ok)
            return True
        except KeyboardInterrupt:  # 취소
            return False

    def _dirty(self):
        """저장하지 않은 그림/편집이 있는지"""
        g = self.gpx_data
        return bool(g) and bool(g.get("drawn") or g.get("edited"))

    def _push_history(self):
        self._history.append(self.gpx_data)   # gpx_data 는 편집할 때마다 새로 만들어지므로 참조만 보관하면 된다
        if len(self._history) > 30:
            del self._history[0]

    def _update_file_label(self):
        g = self.gpx_data
        pts = g["points"]
        total = g["prefix_dist_km"][-1] if g["prefix_dist_km"] else 0.0
        name = "그린 경로" if g.get("drawn") else (self._file_name or "GPX")
        if g.get("edited") and not g.get("drawn"):
            name += " *"
        gap = f" · 끊김 {len(g['gaps'])}" if g.get("gaps") else ""
        self.file_lbl.text = f"{name}\n전체 {len(pts):,}개 · {total:.2f} km{gap}"

    def _clear_view(self):
        self._last_range = None
        self._set_loaded(False)
        self.track_canvas.set_track([], fit=False)
        self.file_lbl.text = "GPX 파일을 불러오세요"
        self.start_slider.value = 0.0
        self.end_slider.value = 1.0
        self.start_idx_field.text = "0"
        self.end_idx_field.text = "0"
        self.start_pct_lbl.text = "0%"
        self.end_pct_lbl.text = "100%"

    def _show_data(self):
        """self.gpx_data 를 화면(지도·슬라이더·라벨)에 반영 (보기 위치는 유지)"""
        g = self.gpx_data
        if g is None or not g["points"]:
            self._clear_view()
            return
        self._update_file_label()
        self._set_loaded(True)
        self.track_canvas.set_track(g["points"], fit=False, gaps=g.get("gaps", ()))
        self.start_slider.value = 0.0
        self.end_slider.value = 1.0
        self._last_range = None
        self._refresh_summary(sync_fields=True)

    def _apply_points(self, points):
        """편집 결과(포인트 목록)를 새 gpx_data 로 만들어 적용"""
        pts = [dict(p, index=i) for i, p in enumerate(points)]
        g = dict(self.gpx_data)
        g["points"] = pts
        g["prefix_dist_km"] = build_prefix_distances_km(pts)
        g["gaps"] = detect_gaps(pts, g["prefix_dist_km"])
        g["edited"] = True
        self.gpx_data = g
        self._show_data()

    # --- 새 경로 그리기 (✏️) ---
    def _lookup_ele(self, latlons):
        """지형 고도 조회 (네트워크). 실패하면 None"""
        try:
            console.show_activity()
        except Exception:
            pass
        try:
            return lookup_elevations(latlons)
        except Exception:
            return None
        finally:
            try:
                console.hide_activity()
            except Exception:
                pass

    def _extend_route(self, away_ll, attach):
        """경로의 (번호, 위치) 점에서 바깥쪽으로 이어 그린다. 끝/시작뿐 아니라 끊긴 곳의 끝에서도 된다"""
        idx, pos = attach
        g = self.gpx_data
        pts = g["points"]
        if not (0 <= idx < len(pts)):
            return False
        anchor = pts[idx]
        if anchor["lat"] is None or anchor["lon"] is None:
            return False
        path = resample_path([(anchor["lat"], anchor["lon"])] + list(away_ll), 8.0)
        add = path[1:]                      # 첫 점은 기존 점 자체
        if not add:
            return False
        new_pts = [make_point(g["ns"], g["mode"], la, lo, new="draw") for la, lo in add]
        self._push_history()
        if pos == "after":
            self._apply_points(pts[: idx + 1] + new_pts + pts[idx + 1 :])
            where = "끝" if idx == len(pts) - 1 else "끊긴 곳"
        else:
            self._apply_points(pts[:idx] + list(reversed(new_pts)) + pts[idx:])   # 앞쪽에 붙이므로 순서를 뒤집어 넣는다
            where = "시작" if idx == 0 else "끊긴 곳"
        self.track_canvas.flash(f"{len(new_pts):,}개 포인트를 {where}에 이어 그렸어요 (↶ 되돌리기)", 3.0)
        return True

    def on_draw_stroke(self, latlon_pts, attach=None):
        """지도에서 한 획을 그었을 때 호출됨 -> 이어 그리기 원 안이었으면 이어 그리고, 아니면 새 획으로 추가"""
        if attach and self.gpx_data and self.gpx_data["points"]:
            if self._extend_route(latlon_pts, attach):
                return
        path = resample_path(latlon_pts, 8.0)   # 듬성듬성한 선을 촘촘하게 (끊긴 곳으로 오인되지 않도록)
        if len(path) < 2:
            return
        if self.gpx_data is not None and not self.gpx_data.get("drawn"):
            if not self._confirm(
                "그린 경로로 교체",
                "불러온 GPX 대신 새로 그리는 경로를 편집합니다.\n(저장하지 않은 편집은 사라져요)",
            ):
                return
            self.gpx_data = None
            self._history = []
            self._file_name = ""
        # 지형 고도는 ⛰ 버튼을 누를 때만 가져온다 (그리는 중에 네트워크를 기다리지 않도록).
        # 그 전까지 새로 그린 구간은 그릴 때의 색(주황)으로 보인다.
        self._push_history()
        if self.gpx_data is None:
            self.gpx_data = make_drawn_gpx([path])
            if not (self.name_field.text or "").strip():
                self.name_field.text = self._apply_rev_suffix("drawn_route")
            self._show_data()
        else:
            g = self.gpx_data
            new_pts = [make_point(g["ns"], g["mode"], la, lo, new="draw") for la, lo in path]
            self._apply_points(g["points"] + new_pts)

    # --- 되돌리기 / 지우기 ---
    def undo_edit(self):
        if not self._history:
            self.track_canvas.flash("되돌릴 편집이 없어요")
            return
        self.gpx_data = self._history.pop()
        self._show_data()

    def clear_drawn(self):
        if not (self.gpx_data and self.gpx_data.get("drawn")):
            self.track_canvas.flash("지울 그린 경로가 없어요")
            return
        if self._confirm("모두 지우기", "그린 경로를 모두 지울까요?", "지우기"):
            self._push_history()
            self.gpx_data = None
            self._show_data()

    # --- 편집 (✂️): 두 지점 사이 삭제 / 끊긴 곳 이어 그리기 ---
    def delete_between(self, i, j):
        """번호 i 부터 j 까지(고른 두 점 포함)의 포인트를 삭제.
        경로의 끝까지 지우면 남는 끝점이 선으로 이어지지 않고, 가운데를 지우면 양쪽만 남는다(끊긴 곳으로 표시)."""
        if not self.gpx_data:
            return
        pts = self.gpx_data["points"]
        if not (0 <= i < j < len(pts)):
            return
        removed = j - i + 1
        if len(pts) - removed < 2:
            self.track_canvas.flash("경로에 점이 2개 이상 남아야 해요 (전체 삭제는 리셋 사용)")
            return
        self._push_history()
        self._apply_points(pts[:i] + pts[j + 1 :])
        self.track_canvas.flash(f"{removed:,}개 포인트를 삭제했어요 (↶ 되돌리기)", 3.5)

    def join_gap(self, a, b, inner, kind="join"):
        """번호 a 와 b 를 그린 선(inner: 사이 점들)으로 잇는다. 시간·고도는 거리 비율로 보간"""
        g = self.gpx_data
        if not g:
            return
        pts = g["points"]
        if not (0 <= a < b < len(pts)):
            return
        pa, pb = pts[a], pts[b]
        if pa["lat"] is None or pb["lat"] is None:
            return
        path = resample_path(
            [(pa["lat"], pa["lon"])] + list(inner) + [(pb["lat"], pb["lon"])], 8.0
        )
        new_ll = path[1:-1]
        existing = b - a - 1
        if existing > 0:
            if not self._confirm(
                "이어 그리기",
                f"두 지점 사이의 기존 포인트 {existing:,}개를 그린 선으로 바꿉니다.",
                "바꾸기",
            ):
                return
        elif not new_ll:
            self.track_canvas.flash("두 지점이 가까워서 이을 필요가 없어요")
            return

        cum = [0.0]
        for k in range(1, len(path)):
            cum.append(cum[-1] + haversine_km(path[k - 1][0], path[k - 1][1], path[k][0], path[k][1]))
        total = cum[-1]
        ta, tb = _parse_iso(pa["time"]), _parse_iso(pb["time"])

        def to_float(text):
            try:
                return float(text)
            except (TypeError, ValueError):
                return None

        ea, eb = to_float(pa["ele"]), to_float(pb["ele"])

        # 고도: 양 끝점 고도가 둘 다 있으면 거리 비율로 직선 보간 (네트워크 조회 없음).
        # 지형 고도는 ⛰ 버튼을 누를 때 가져와 적용한다 (그 전까지 이은 구간은 분홍색으로 표시).
        new_pts = []
        for k, (lat, lon) in enumerate(new_ll, start=1):
            f = cum[k] / total if total > 0 else 0.5
            tt = ""
            if ta and tb and tb[0] >= ta[0]:
                tt = _format_iso(ta[0] + (tb[0] - ta[0]) * f, ta[1], ta[2])
            ele = (ea + (eb - ea) * f) if (ea is not None and eb is not None) else None
            new_pts.append(make_point(g["ns"], g["mode"], lat, lon, ele, tt, new=kind))

        self._push_history()
        self._apply_points(pts[: a + 1] + new_pts + pts[b:])
        self.track_canvas.flash(f"{len(new_pts):,}개 포인트로 이었어요 · ⛰로 지형 고도 적용 (↶ 되돌리기)", 4.0)

    def fill_elevation(self):
        """⛰ 버튼: 새로 그린 구간(그리기/이어 그리기)과 고도가 빈 포인트에 지형(DEM) 고도를 적용한다.
        기존 GPX 포인트와 이어지는 구간은 양 끝의 실제 고도와 어긋나지 않도록 차이를 거리 비율로 보정한다."""
        g = self.gpx_data
        if not g:
            self.track_canvas.flash("고도를 적용할 경로가 없어요")
            return
        pts = g["points"]
        n = len(pts)
        target = [i for i, p in enumerate(pts)
                  if p["lat"] is not None and (p.get("new") or not p["ele"])]
        if not target:
            self.track_canvas.flash("적용할 그린 구간이 없어요 (모든 포인트에 이미 고도가 있어요)")
            return
        tset = set(target)
        runs, k = [], 0
        while k < len(target):
            a0 = k
            while k + 1 < len(target) and target[k + 1] == target[k] + 1:
                k += 1
            runs.append((target[a0], target[k]))
            k += 1
        anchors = set()
        for i, j in runs:
            if i - 1 >= 0 and (i - 1) not in tset and pts[i - 1]["lat"] is not None:
                anchors.add(i - 1)
            if j + 1 < n and (j + 1) not in tset and pts[j + 1]["lat"] is not None:
                anchors.add(j + 1)
        query = sorted(tset | anchors)
        res = self._lookup_ele([(pts[i]["lat"], pts[i]["lon"]) for i in query])
        if not res:
            self.track_canvas.flash("고도 조회에 실패했어요 (인터넷 연결 확인)", 3.5)
            return
        dem = dict(zip(query, res[0]))
        prefix = g["prefix_dist_km"]

        def ele_of(i):
            try:
                return float(pts[i]["ele"])
            except (TypeError, ValueError):
                return None

        new = list(pts)
        for i, j in runs:
            a, b = i - 1, j + 1
            ea = ele_of(a) if a in anchors else None
            eb = ele_of(b) if b in anchors else None
            off_a = (ea - dem[a]) if ea is not None else None
            off_b = (eb - dem[b]) if eb is not None else None
            if off_a is None:
                off_a = off_b if off_b is not None else 0.0
            if off_b is None:
                off_b = off_a
            span = (prefix[b] - prefix[a]) if (a in anchors and b in anchors) else 0.0
            for q in range(i, j + 1):
                f = ((prefix[q] - prefix[a]) / span) if span > 0 else 0.5
                new[q] = with_ele(pts[q], dem[q] + off_a + (off_b - off_a) * f)
        self._push_history()
        self._apply_points(new)
        self.track_canvas.flash(f"⛰ {len(target):,}개 포인트에 지형 고도를 적용했어요 (↶ 되돌리기)", 3.5)

    # --- 파일명 탭: 경로로 이동 ---
    def on_file_tap(self, sender):
        if not self.gpx_data or not self.gpx_data["points"]:
            return
        self.track_canvas._hide_layer_menu()
        self.track_canvas.fit_to_track()      # 경로 전체가 보이도록 이동·확대 (북쪽을 위로)
        self.track_canvas.set_needs_display()

    # --- 리셋 ---
    def on_reset(self, sender):
        """불러온 GPX 경로·정보와 그린 경로를 모두 지운다 (지도 보기 위치와 지도 종류는 유지)"""
        if self.gpx_data is None:
            dialogs.hud_alert("지울 경로가 없어요")
            return
        if not self._confirm("리셋", "불러온 GPX와 그린 경로를 모두 지울까요?", "지우기"):
            return
        self._history = []
        self.gpx_data = None
        self._file_name = ""
        self.name_field.text = ""
        self._clear_view()

    # --- 역방향 ---
    def _apply_rev_suffix(self, text):
        text = (text or "").strip()
        if not text:
            return text
        stem, ext = (text[:-4], text[-4:]) if text.lower().endswith(".gpx") else (text, "")
        if self._reverse and not stem.endswith("_rev"):
            stem += "_rev"
        elif not self._reverse and stem.endswith("_rev"):
            stem = stem[:-4]
        return stem + ext

    def on_reverse_toggle(self, sender):
        self._reverse = bool(sender.value)
        self.name_field.text = self._apply_rev_suffix(self.name_field.text)
        self.track_canvas.set_reversed(self._reverse)
        self._last_range = None
        self._refresh_summary(sync_fields=False)

    # --- 위치 검색 / VWorld 키 ---
    def on_search(self, sender):
        try:
            choice = SearchSheet.ask()
        except Exception as e:
            dialogs.hud_alert(f"검색 실패: {e}", "error")
            return
        if not choice:
            return
        self.track_canvas.goto(choice["lat"], choice["lon"], 16.0)
        self.track_canvas.set_marker(choice["lat"], choice["lon"], choice["title"])

    def on_vworld_setup(self):
        try:
            text = console.input_alert(
                "VWorld 키 설정",
                "vworld.kr 에서 발급받은 인증키를 입력하세요.\n(비우고 저장하면 키를 지웁니다)",
                VWORLD_KEY,
                "저장",
            )
        except KeyboardInterrupt:  # 취소
            return
        try:
            save_vworld_key(text)
        except Exception as e:
            dialogs.hud_alert(f"키 저장 실패: {e}", "error")
            return
        if not VWORLD_KEY and self.track_canvas.layer.startswith("vworld"):
            self.track_canvas.set_layer(DEFAULT_LAYER)
        self.track_canvas.refresh_tiles()
        if VWORLD_KEY:
            dialogs.hud_alert("VWorld 키 저장됨 · 🗺에서 국토부 지도를 고르세요", "success")
        else:
            dialogs.hud_alert("VWorld 키를 지웠어요")

    # --- 불러오기 / 저장 ---
    def load_gpx(self, sender):
        if self._dirty() and not self._confirm(
            "GPX 불러오기", "그리거나 편집한 내용이 사라집니다. 계속할까요?"
        ):
            return
        picked = dialogs.pick_document(types=["public.xml", "org.topografix.gpx", "public.data"])
        if not picked:
            return
        filepath = picked[0] if isinstance(picked, (list, tuple)) else picked
        try:
            gpx = parse_gpx(filepath)
            pts = gpx["points"]
            if not pts:
                dialogs.hud_alert("트랙/경로 포인트를 찾지 못했습니다.", "error")
                return
            self.gpx_data = gpx
            self._history = []
            self._file_name = os.path.basename(filepath)

            base_name = os.path.splitext(os.path.basename(filepath))[0]
            self._update_file_label()
            self.name_field.text = self._apply_rev_suffix(f"{base_name}_cut")

            self._set_loaded(True)
            self.track_canvas.set_reversed(self._reverse)
            self.track_canvas.set_track(pts, gaps=gpx.get("gaps", ()))
            self.start_slider.value = 0.0
            self.end_slider.value = 1.0
            self._last_range = None
            self._refresh_summary(sync_fields=True)
        except Exception as e:
            dialogs.hud_alert(f"불러오기 실패: {e}", "error")

    def save_gpx(self, sender):
        if not self.gpx_data or not self.gpx_data["points"]:
            dialogs.hud_alert("먼저 GPX 파일을 불러오세요.", "error")
            return

        try:
            choice = dialogs.alert(
                "저장 위치 선택",
                "잘라낸 GPX 파일을 어디에 저장할까요?" + ("\n(역방향으로 저장됩니다)" if self._reverse else ""),
                "Pythonista 앱 내",
                "클라우드·파일 앱(공유)",
            )
        except KeyboardInterrupt:  # 취소
            return
        if choice not in (1, 2):
            return

        s_idx, e_idx = self._get_indices()
        raw_name = (self.name_field.text or "").strip() or "trimmed_track"
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", raw_name)
        if not safe_name.lower().endswith(".gpx"):
            safe_name += ".gpx"

        docs_dir = os.path.expanduser("~/Documents")
        os.makedirs(docs_dir, exist_ok=True)
        out_path = os.path.join(docs_dir, safe_name)

        try:
            save_trimmed_gpx(
                self.gpx_data, s_idx, e_idx, out_path,
                new_name=os.path.splitext(safe_name)[0],
                reverse=self._reverse,
            )
            if choice == 1:
                dialogs.hud_alert(f"저장 완료: {safe_name}", "success")
            else:
                present_share_sheet(out_path, anchor_view=self.save_btn)
        except Exception as e:
            dialogs.hud_alert(f"저장 실패: {e}", "error")


if __name__ == "__main__":
    view = GPXTrimmerView()
    view.present("fullscreen")
