"""refwave 的内部实现。

磁盘格式（每页 4096 字节，页号从 0 起）
======================================

页 0 是锚页，前后两个 48 字节半区各存一份完全相同、带 CRC32 自描述的
提交指针（锚序号、提交序号、提交首页号、分片页数、波形页高水位）。强停把
一次页写撕成“新的前 2048 字节 + 旧的后 2048 字节”时，至少前半区完好，
因此锚指针总能恢复；两半区都失效时退回全盘扫描，找不到完整提交则按零页
新盘重建。

其余页只追加、从不覆写：

* 波形页：整页恰好存一条 4096 字节波形，按内容（BLAKE2b 摘要）去重；
* 提交页：一个或多个连续分片，CRC32 校验，载荷开头是波形索引表
  （id/页号/摘要的定长记录），其后是 TLV 程序记录流，构成该提交时刻的
  完整自描述快照。

一笔修改的落盘顺序是：先追加新波形页，再追加提交分片，最后覆写锚页。
锚页未回执则整笔缺席，锚页回执则其引用的所有页此前均已持久，整笔生效。
"""

from __future__ import annotations

import hashlib
import threading
import zlib

__all__ = ["Station", "open"]

PAGE_SIZE = 4096
WAVE_SIZE = 4096
N_TRACKS = 128
MAX_NAME_BYTES = 16
MAX_PROGRAMS = 8
CARD_PAGE_QUOTA = 160
MAX_DISTINCT_WAVES = 136

_MAGIC_ANCHOR = b"RWBK"
_MAGIC_COMMIT = b"RWCM"
_ANCHOR_HALF = 48
_ANCHOR_BODY = 34          # 4 + 8 + 8 + 4 + 2 + 4(高水位) + 4(crc)
_COMMIT_HDR = 22           # 4 + 8 + 2 + 2 + 2 + 4(crc)
_COMMIT_PAYLOAD = PAGE_SIZE - _COMMIT_HDR
_BLOB_PROG = 1
_NO_PAGE = 0xFFFFFFFF
_DIGEST = 16


class _Corrupt(Exception):
    """磁盘上找不到一笔完整有效的提交。"""


# --------------------------------------------------------------------------
# 内存结构
# --------------------------------------------------------------------------

class _Wave:
    __slots__ = ("wid", "page", "digest")

    def __init__(self, wid, page, digest):
        self.wid = wid
        self.page = page          # 磁盘页号；_NO_PAGE 表示尚未落盘
        self.digest = digest


class _Prog:
    __slots__ = ("name", "parent", "overrides")

    def __init__(self, name, parent, overrides):
        self.name = name
        # parent 为直接母程序名；R 的 parent 为 None
        self.parent = parent
        # 道号 -> 波形 id；只记录本程序单独定标的道，其余道沿母程序解析
        self.overrides = overrides


class _State:
    def __init__(self):
        self.seq = 0
        self.progs = {}                       # name -> _Prog
        self.waves = {}                       # wid -> _Wave
        self.hash_to_id = {}                  # digest -> wid
        self.next_id = 1
        self.top_wave_page = 0                # 已占用的最高波形页号
        self.pending = {}                     # 新 wid -> 待落盘波形 bytes


# --------------------------------------------------------------------------
# 锚页编解码
# --------------------------------------------------------------------------

def _encode_anchor(anchor_seq, commit_seq, commit_page, n_frag, top_wave_page):
    body = (
        _MAGIC_ANCHOR
        + anchor_seq.to_bytes(8, "big")
        + commit_seq.to_bytes(8, "big")
        + commit_page.to_bytes(4, "big")
        + n_frag.to_bytes(2, "big")
        + top_wave_page.to_bytes(4, "big")
    )
    body += zlib.crc32(body).to_bytes(4, "big")
    assert len(body) == _ANCHOR_BODY
    half = body + b"\x00" * (_ANCHOR_HALF - len(body))
    page = half + half
    return page + b"\x00" * (PAGE_SIZE - len(page))


def _decode_anchor(buf):
    """优先前半区（撕页时前半区必为完整的新数据），再试后半区。"""
    for off in (0, _ANCHOR_HALF):
        half = bytes(buf[off:off + _ANCHOR_HALF])
        if len(half) != _ANCHOR_HALF or half[:4] != _MAGIC_ANCHOR:
            continue
        # 新版锚体 34 字节：前 30 字节数据 + 4 字节 CRC；兼容旧版 30 字节
        body_new, body_old = half[:34], half[:30]
        if (len(body_new) == 34
                and zlib.crc32(body_new[:30]) == int.from_bytes(body_new[30:34], "big")):
            body = body_new
            top_wave_page = int.from_bytes(half[26:30])
        elif zlib.crc32(body_old[:26]) == int.from_bytes(body_old[26:30], "big"):
            body = body_old
            top_wave_page = int.from_bytes(half[20:24]) - 1
        else:
            continue
        anchor_seq = int.from_bytes(body[4:12], "big")
        commit_seq = int.from_bytes(body[12:20], "big")
        commit_page = int.from_bytes(body[20:24], "big")
        n_frag = int.from_bytes(body[24:26], "big")
        if commit_page == _NO_PAGE or n_frag < 1:
            continue
        return anchor_seq, commit_seq, commit_page, n_frag, top_wave_page
    raise _Corrupt("anchor page unusable")


# --------------------------------------------------------------------------
# 提交分片编解码
# --------------------------------------------------------------------------

def _encode_fragment(seq, n_frag, frag_idx, payload):
    head = (
        _MAGIC_COMMIT
        + seq.to_bytes(8, "big")
        + n_frag.to_bytes(2, "big")
        + frag_idx.to_bytes(2, "big")
        + len(payload).to_bytes(2, "big")
    )
    crc = zlib.crc32(head + payload)
    page = head + crc.to_bytes(4, "big") + payload
    return page + b"\x00" * (PAGE_SIZE - len(page))


def _decode_fragment(buf, expect_seq, expect_n, expect_idx):
    buf = bytes(buf)
    if buf[:4] != _MAGIC_COMMIT:
        raise _Corrupt("bad fragment magic")
    seq = int.from_bytes(buf[4:12], "big")
    n_frag = int.from_bytes(buf[12:14], "big")
    frag_idx = int.from_bytes(buf[14:16], "big")
    payload_len = int.from_bytes(buf[16:18], "big")
    crc = int.from_bytes(buf[18:22], "big")
    if (seq, n_frag, frag_idx) != (expect_seq, expect_n, expect_idx):
        raise _Corrupt("fragment header mismatch")
    if payload_len > _COMMIT_PAYLOAD or 22 + payload_len > len(buf):
        raise _Corrupt("fragment length out of range")
    payload = buf[22:22 + payload_len]
    if zlib.crc32(buf[:18] + payload) != crc:
        raise _Corrupt("fragment checksum mismatch")
    return payload


# --------------------------------------------------------------------------
# 提交载荷（TLV  blob 流，blob 可跨分片）
# --------------------------------------------------------------------------

def _parse_blobs(buf):
    blobs = []
    pos = 0
    n = len(buf)
    while pos < n:
        if pos + 3 > n:
            raise _Corrupt("truncated blob header")
        kind = buf[pos]
        length = int.from_bytes(buf[pos + 1:pos + 3], "big")
        end = pos + 3 + length
        if length == 0 or end > n:
            raise _Corrupt("bad blob length")
        blobs.append((kind, bytes(buf[pos + 3:end])))
        pos = end
    return blobs


_WAVE_REC = 2 + 4 + _DIGEST     # 波形索引记录定长 22 字节，无 TLV 头


def _encode_prog_blob(prog, name_index, parent_index, id_to_idx):
    """紧凑程序记录（TLV）：
    1 字节名称长度 + 名称(<=16) + 母程序索引(1, 0=根) +
    覆盖位图 16 字节 + 各覆盖道波形序号(每条 2 字节)
    """
    name_b = prog.name.encode("utf-8")
    data = bytes((len(name_b),)) + name_b
    data += (parent_index + 1).to_bytes(1, "big")
    bitmap = bytearray(N_TRACKS // 8)
    for track in prog.overrides:
        bitmap[track // 8] |= 1 << (track % 8)
    data += bytes(bitmap)
    for track in sorted(prog.overrides):
        data += id_to_idx[prog.overrides[track]].to_bytes(2, "big")
    return bytes((_BLOB_PROG,)) + len(data).to_bytes(2, "big") + data


def _decode_prog_blob(data):
    if len(data) < 2:
        raise _Corrupt("program record too short")
    nlen = data[0]
    if not (1 <= nlen <= MAX_NAME_BYTES) or len(data) < 1 + nlen + 1 + 16:
        raise _Corrupt("bad program record header")
    try:
        name = data[1:1 + nlen].decode("utf-8")
    except UnicodeDecodeError:
        raise _Corrupt("invalid UTF-8 program name")
    pos = 1 + nlen
    parent_code = data[pos]
    pos += 1
    bitmap = data[pos:pos + 16]
    pos += 16
    tracks = [
        byte * 8 + bit
        for byte, bits in enumerate(bitmap)
        for bit in range(8)
        if bits & (1 << bit)
    ]
    tail = data[pos:]
    if len(tail) != 2 * len(tracks):
        raise _Corrupt("program record tail length mismatch")
    entries = [
        (track, int.from_bytes(tail[2 * k:2 * k + 2], "big"))
        for k, track in enumerate(tracks)
    ]
    return name, parent_code, entries


def _split_fragments(payload):
    return [
        payload[i:i + _COMMIT_PAYLOAD]
        for i in range(0, len(payload), _COMMIT_PAYLOAD)
    ] or [b""]


def _build_commit_payload(wave_records, prog_blobs):
    """提交载荷 = 2 字节波形记录数 + 定长波形索引 + TLV 程序记录流。"""
    if len(wave_records) >= 1 << 16:
        raise _Corrupt("too many waveform records for one commit")
    head = len(wave_records).to_bytes(2, "big")
    body = b"".join(
        wid.to_bytes(2, "big") + page.to_bytes(4, "big") + digest
        for wid, page, digest in wave_records
    )
    return head + body + b"".join(prog_blobs)


# --------------------------------------------------------------------------
# 参数校验
# --------------------------------------------------------------------------

def _check_name(name):
    if not isinstance(name, str):
        raise ValueError("program name must be a str")
    raw = name.encode("utf-8")
    if not (1 <= len(raw) <= MAX_NAME_BYTES):
        raise ValueError("program name must be 1..16 UTF-8 bytes")
    return raw


def _check_track(track):
    if isinstance(track, bool) or not isinstance(track, int):
        raise ValueError("track number must be an int")
    if not (0 <= track < N_TRACKS):
        raise ValueError("track number out of range 0..127")


def _check_wave(wave):
    if type(wave) is not bytes or len(wave) != WAVE_SIZE:
        raise ValueError("waveform must be exactly 4096 bytes")


def _check_disk(disk):
    for attr in ("pages", "read", "write"):
        if not callable(getattr(disk, attr, None)):
            raise ValueError("invalid disk object")


# --------------------------------------------------------------------------
# Station
# --------------------------------------------------------------------------

class Station:
    """一个工作盘上的探伤站实例，线程安全。"""

    def __init__(self, disk, state):
        self._disk = disk
        self._state = state
        self._lock = threading.RLock()

    # -- 基础查询 ----------------------------------------------------------

    def _resolve_id(self, prog_name, track):
        """沿直接母程序链解析一道最终生效的波形 id。"""
        state = self._state
        cur = prog_name
        while True:
            prog = state.progs[cur]
            wid = prog.overrides.get(track)
            if wid is not None:
                return wid
            cur = prog.parent   # R 覆盖全部 128 道，链必终止

    def _load_wave(self, entry):
        """从波形页读回完整波形并校验摘要；不做内存缓存，重复读分别计页。"""
        buf = bytes(self._disk.read(entry.page))
        if len(buf) != WAVE_SIZE or hashlib.blake2b(
            buf, digest_size=_DIGEST
        ).digest() != entry.digest:
            raise _Corrupt("waveform page unreadable")
        return buf

    def _intern(self, wave):
        state = self._state
        digest = hashlib.blake2b(wave, digest_size=_DIGEST).digest()
        if digest in state.hash_to_id:
            return state.hash_to_id[digest]
        wid = state.next_id
        if wid >= 1 << 16:
            raise ValueError("waveform identifier space exhausted on this disk")
        state.next_id += 1
        state.waves[wid] = _Wave(wid, _NO_PAGE, digest)
        state.hash_to_id[digest] = wid
        state.pending[wid] = wave
        return wid

    # -- 公共 API ----------------------------------------------------------

    def derive(self, child, parent):
        _check_name(child)
        _check_name(parent)
        with self._lock:
            state = self._state
            if parent not in state.progs:
                raise ValueError("parent program not present: %r" % parent)
            if child in state.progs:
                raise ValueError("program name already present: %r" % child)
            if len(state.progs) >= MAX_PROGRAMS:
                raise ValueError("at most %d programs may be present" % MAX_PROGRAMS)
            state.progs[child] = _Prog(child, parent, {})
            self._commit()
        return None

    def tune(self, name, track, wave):
        _check_name(name)
        _check_track(track)
        _check_wave(wave)
        with self._lock:
            state = self._state
            if name not in state.progs:
                raise ValueError("program not present: %r" % name)
            wid = self._intern(wave)
            # 无论波形内容是否与原值相同，都落一条本程序自己的定标关系
            state.progs[name].overrides[track] = wid
            self._commit()
        return None

    def read(self, name, track):
        _check_name(name)
        _check_track(track)
        with self._lock:
            state = self._state
            if name not in state.progs:
                raise ValueError("program not present: %r" % name)
            wid = self._resolve_id(name, track)
            buf = self._load_wave(state.waves[wid])
            return buf, max(buf) - min(buf)

    def drop(self, name):
        _check_name(name)
        with self._lock:
            state = self._state
            if name == "R":
                raise ValueError("root program R cannot be dropped")
            if name not in state.progs:
                raise ValueError("program not present: %r" % name)
            dropped = state.progs[name]
            # 直接子程序在撤下瞬间固化全部 128 道，转挂到被撤程序的母程序
            for child in state.progs.values():
                if child.parent == name:
                    for track in range(N_TRACKS):
                        if track not in child.overrides:
                            child.overrides[track] = self._resolve_id(
                                dropped.name, track
                            )
                    child.parent = dropped.parent
            del state.progs[name]
            self._commit()
        return None

    def pack(self, blank):
        _check_disk(blank)
        if blank.pages() != 0:
            raise ValueError("pack target must be a zero-page blank card")
        with self._lock:
            snapshot = self._take_snapshot()
        # 落卡 I/O 不持本站锁：半写暂停期间本站仍可定标与读回
        self._write_card(blank, snapshot)
        return None

    # -- 快照与交卡 --------------------------------------------------------

    def _take_snapshot(self):
        state = self._state
        remap = {}
        waves = {}
        for prog in state.progs.values():
            for wid in prog.overrides.values():
                if wid not in remap:
                    new_id = len(remap) + 1
                    remap[wid] = new_id
                    waves[new_id] = self._load_wave(state.waves[wid])
        # 稳定的程序顺序：R 最先，其余按名称
        names = sorted(state.progs, key=lambda n: (n != "R", n))
        name_index = {name: idx for idx, name in enumerate(names)}
        progs = []
        for name in names:
            prog = state.progs[name]
            parent_idx = (-1 if prog.parent is None
                          else name_index[prog.parent])
            progs.append((name, parent_idx, sorted(
                (t, remap[w]) for t, w in prog.overrides.items()
            )))
        return {"seq": state.seq, "progs": progs, "waves": waves}

    def _write_card(self, blank, snapshot):
        waves = snapshot["waves"]
        wave_records = []
        for new_id in sorted(waves):
            wave = waves[new_id]
            digest = hashlib.blake2b(wave, digest_size=_DIGEST).digest()
            wave_records.append((new_id, new_id, digest))
        prog_blobs = []
        for name, parent_idx, entries in snapshot["progs"]:
            prog_blobs.append(_encode_prog_blob(
                _Prog(name, None, dict(entries)), 0, parent_idx,
                {w: w for _t, w in entries},
            ))
        payload = _build_commit_payload(wave_records, prog_blobs)
        fragments = _split_fragments(payload)
        frag_base = 1 + len(waves)
        anchor = _encode_anchor(
            snapshot["seq"] + 1, snapshot["seq"] + 1,
            frag_base, len(fragments), len(waves),
        )
        # 空卡先落锚页（此时引用的页尚不存在，中途强停则该卡按空盘重建）
        blank.write(0, anchor)
        for new_id in sorted(waves):
            blank.write(new_id, waves[new_id])
        for idx, chunk in enumerate(fragments):
            blank.write(
                frag_base + idx,
                _encode_fragment(snapshot["seq"] + 1, len(fragments), idx, chunk),
            )
        # 最后一笔覆锚即提交点；正常路径下内容与首锚相同
        blank.write(0, anchor)

    # -- 本站落盘 ----------------------------------------------------------

    def _commit(self):
        state = self._state
        n_pages = self._disk.pages()
        # intern 已按摘要去重，page 未分配的条目必然是全新内容，各占一新页
        fresh = [
            entry for entry in state.waves.values()
            if entry.page == _NO_PAGE
        ]
        next_page = max(n_pages, 1, state.top_wave_page + 1)
        for entry in fresh:
            entry.page = next_page
            next_page += 1
        state.top_wave_page = max(state.top_wave_page, next_page - 1)

        wave_records = []
        for wid in sorted(state.waves):
            entry = state.waves[wid]
            wave_records.append((wid, entry.page, entry.digest))
        names = sorted(state.progs, key=lambda n: (n != "R", n))
        name_index = {name: idx for idx, name in enumerate(names)}
        id_map = {wid: wid for wid in state.waves}
        prog_blobs = []
        for name in names:
            prog = state.progs[name]
            parent_idx = (-1 if prog.parent is None
                          else name_index[prog.parent])
            prog_blobs.append(_encode_prog_blob(
                prog, name_index[name], parent_idx, id_map
            ))
        payload = _build_commit_payload(wave_records, prog_blobs)
        fragments = _split_fragments(payload)
        frag_base = next_page
        next_page += len(fragments)

        state.seq += 1
        anchor = _encode_anchor(
            state.seq, state.seq, frag_base, len(fragments),
            state.top_wave_page,
        )
        if n_pages == 0:
            # 零页初始化：先占锚页，再追加内容，最后覆锚定稿
            self._disk.write(0, anchor)
        # 新波形的数据在 tune 时以 bytes 持有；这里按 id 取待写字节
        for entry in fresh:
            self._disk.write(entry.page, state.pending[entry.wid])
        for idx, chunk in enumerate(fragments):
            self._disk.write(
                frag_base + idx,
                _encode_fragment(state.seq, len(fragments), idx, chunk),
            )
        self._disk.write(0, anchor)
        state.pending.clear()


# --------------------------------------------------------------------------
# 开站与恢复
# --------------------------------------------------------------------------

def open(disk):  # noqa: A001 - 题目指定的接口名
    _check_disk(disk)
    if disk.pages() == 0:
        return Station(disk, _initialize(disk))
    try:
        anchor = _decode_anchor(disk.read(0))
        state = _load_commit(disk, anchor)
    except _Corrupt:
        # 前半区可能指向一笔未回执的提交：全盘扫描最高的完整提交
        state = _scan_commits(disk)
        if state is None:
            state = _initialize(disk)
    return Station(disk, state)

def _initialize(disk):
    """零页新盘：只有 R，128 道全是 4096 个零字节。"""
    state = _State()
    zero = b"\x00" * WAVE_SIZE
    digest = hashlib.blake2b(zero, digest_size=_DIGEST).digest()
    state.waves[1] = _Wave(1, _NO_PAGE, digest)
    state.hash_to_id[digest] = 1
    state.next_id = 2
    state.pending[1] = zero
    state.progs["R"] = _Prog("R", None, {i: 1 for i in range(N_TRACKS)})
    Station(disk, state)._commit()
    return state


def _load_commit(disk, anchor):
    _anchor_seq, commit_seq, commit_page, n_frag, top_wave_page = anchor
    n_pages = disk.pages()
    if commit_page < 1 or n_frag < 1 or commit_page + n_frag > n_pages:
        raise _Corrupt("commit location out of disk")
    payload = b""
    for idx in range(n_frag):
        payload += _decode_fragment(
            disk.read(commit_page + idx), commit_seq, n_frag, idx
        )

    state = _State()
    if len(payload) < 2:
        raise _Corrupt("empty commit payload")
    n_wave_records = int.from_bytes(payload[:2], "big")
    cursor = 2
    wave_end = cursor + n_wave_records * _WAVE_REC
    if n_wave_records == 0 or wave_end > len(payload):
        raise _Corrupt("bad wave record table")
    for _ in range(n_wave_records):
        rec = payload[cursor:cursor + _WAVE_REC]
        cursor += _WAVE_REC
        wid = int.from_bytes(rec[0:2], "big")
        page = int.from_bytes(rec[2:6], "big")
        digest = rec[6:6 + _DIGEST]
        if wid == 0 or wid in state.waves:
            raise _Corrupt("duplicate wave id")
        if page >= n_pages or page < 1:
            raise _Corrupt("wave page out of disk")
        state.waves[wid] = _Wave(wid, page, digest)
        if digest in state.hash_to_id:
            raise _Corrupt("duplicate wave content")
        state.hash_to_id[digest] = wid

    # 其余载荷是 TLV 程序记录流
    prog_blobs = _parse_blobs(payload[wave_end:])
    if any(kind != _BLOB_PROG for kind, _d in prog_blobs):
        raise _Corrupt("unexpected blob kind in program section")
    pending_progs = [data for _kind, data in prog_blobs]

    if not state.waves:
        raise _Corrupt("commit contains no waveforms")

    # 程序记录为定长紧凑格式；母程序以记录序号引用，两阶段构建
    parsed_progs = []
    names_seen = set()
    for data in pending_progs:
        name, parent_code, entries = _decode_prog_blob(data)
        if name in names_seen:
            raise _Corrupt("duplicate program name")
        names_seen.add(name)
        # parent_code 为 0 表示根；否则母程序记录序号 = parent_code - 1
        if parent_code != 0 and not (1 <= parent_code <= len(pending_progs)):
            raise _Corrupt("parent index out of range")
        if parent_code - 1 == len(parsed_progs) and parent_code != 0:
            raise _Corrupt("program cannot be its own parent")
        overrides = {}
        for track, wid in entries:
            if wid not in state.waves:
                raise _Corrupt("track references missing waveform")
            overrides[track] = wid
        parsed_progs.append((name, parent_code, overrides))

    if len(parsed_progs) > MAX_PROGRAMS or not parsed_progs:
        raise _Corrupt("bad program count")
    root_count = sum(1 for _n, code, _o in parsed_progs if code == 0)
    if root_count != 1 or parsed_progs[0][0] != "R" or parsed_progs[0][1] != 0:
        raise _Corrupt("commit must contain exactly one root R at index 0")
    for idx, (name, parent_code, overrides) in enumerate(parsed_progs):
        if idx == 0:
            parent = None
        else:
            parent = parsed_progs[parent_code - 1][0]
        state.progs[name] = _Prog(name, parent, overrides)

    # 损坏数据可能编码出母程序环：沿链上溯必须在程序数内终止于 R
    for name in state.progs:
        seen, cur = set(), name
        while cur is not None:
            if cur in seen:
                raise _Corrupt("parent cycle detected")
            seen.add(cur)
            if len(seen) > len(state.progs):
                raise _Corrupt("parent chain too long")
            cur = state.progs[cur].parent

    r_prog = state.progs["R"]
    if r_prog.parent is not None or set(r_prog.overrides) != set(range(N_TRACKS)):
        raise _Corrupt("R must calibrate every track")
    for prog in state.progs.values():
        if prog.parent is not None and prog.parent not in state.progs:
            raise _Corrupt("dangling parent reference")

    state.next_id = max(state.waves) + 1
    state.seq = commit_seq
    state.top_wave_page = top_wave_page
    return state


def _scan_commits(disk):
    """锚页失效时的兜底：全盘找序号最高的完整提交（仅恢复路径使用）。"""
    n_pages = disk.pages()
    groups = {}
    for page in range(1, n_pages):
        buf = disk.read(page)
        if bytes(buf[:4]) != _MAGIC_COMMIT:
            continue
        seq = int.from_bytes(buf[4:12], "big")
        n_frag = int.from_bytes(buf[12:14], "big")
        idx = int.from_bytes(buf[14:16], "big")
        if n_frag < 1 or idx >= n_frag:
            continue
        groups.setdefault((seq, n_frag), {})[idx] = page
    best = None
    for (seq, n_frag), pages in groups.items():
        # 分片必须从同一基页连续排布，且每片都能通过 CRC
        if len(pages) != n_frag or sorted(pages) != list(range(n_frag)):
            continue
        base = pages[0]
        anchor = (seq, seq, base, n_frag, 0)
        try:
            state = _load_commit(disk, anchor)
        except _Corrupt:
            continue
        state.top_wave_page = max(
            entry.page for entry in state.waves.values()
        )
        if best is None or state.seq > best.seq:
            best = state
    return best
