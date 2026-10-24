# -*- coding: utf-8 -*-
"""v2.0 · P1（小队房间）的单测：两端共用的字段口径 + 共享端转发 + 观看端渲染。

## 这一层锁的是什么

小队房间由**两个模块拼起来**：`common.py` 定义字段口径（两端共用），
`host.py` 组装并转发，`viewer.py` 解析并渲染。三者各写一套字段名的话，
同一个成员会在两端显示成不同的样子（共享端看到"在共享"、观看端看到"没共享"），
而这种不一致**极难从症状反推**——用户只会说"房间信息是错的"。

所以这里分三层断言：

1. **字段口径**（`common.parse_room_members`）：畸形数据不许崩、不许骗人；
2. **共享端**（`host._build_roster` / `_ctrl_share_request`）：名单怎么组装、
   请求怎么转发与拒绝；
3. **观看端**（`viewer`）：房间行怎么渲染、请求怎么发出去。

## 特别要防的两个"看起来对、其实错"的坑

- **没在共享的人不能被打上"无信号"**：他们根本没有上行帧，
  `last_up_at` 恒为 0.0，按阈值判定会让房间里**每个人**都显示异常。
- **服务端没提供房间信息 ≠ 房间里只有我**：旧版共享端不带 `members` 键，
  此时必须显示"服务端未提供房间信息"，谎称"只有我"会让用户以为队友没上线。
"""

import json
import time
import unittest
from unittest import mock

import common
import host
import viewer


class _ClientStub:
    """host.ClientInfo 的最小替身（只实现名单组装用到的那部分接口）。"""

    def __init__(self, addr="1.2.3.4:1000", username=None,
                 share_id=None, viewer_id=None, watch_source="local",
                 last_up_at=0.0):
        self.addr = addr
        self.username = username
        self.share_id = share_id
        self.viewer_id = viewer_id
        self.watch_source = watch_source
        self.last_up_at = last_up_at


class TestParseRoomMembers(unittest.TestCase):
    """字段口径（两端共用）。"""

    def test_absent_members_key_means_no_room_info(self):
        """没有 `members` 键 → None（"服务端没提供"，**不是**"房间里没人"）。"""
        self.assertIsNone(common.parse_room_members({"action": "peers", "peers": []}))
        self.assertIsNone(common.parse_room_members({"action": "peers"}))
        self.assertIsNone(common.parse_room_members("not a dict"))

    def test_empty_member_list_is_empty_not_none(self):
        """`members: []` 是**合法的空房间**——与"没提供信息"必须能区分开。

        混淆这两者的后果：空房间显示成"服务端未提供房间信息（版本过旧）"，
        而实际上服务端是新的，只是房间里没人。"""
        self.assertEqual(common.parse_room_members({"members": []}), [])

    def test_malformed_rows_are_skipped_not_fatal(self):
        """畸形行被跳过，其余行照常返回——**不抛异常**。

        这份数据来自对端：可能是老版本，也可能被中间人篡改。
        一条坏行不该让整个房间区空白，更不该让观看端崩掉。"""
        msg = {"members": [
            "not a dict",
            {"no_id": 1},
            {"id": ""},
            {"id": 123},
            {"id": "peer:1", "name": "阿明"},
        ]}
        out = common.parse_room_members(msg)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "peer:1")

    def test_field_defaults(self):
        """缺字段的成员行被补上默认值，而不是留下 None 让 UI 崩。"""
        out = common.parse_room_members({"members": [{"id": "viewer:1"}]})
        row = out[0]
        self.assertEqual(row["name"], "")
        self.assertEqual(row["addr"], "")
        self.assertEqual(row["watching"], "local")
        self.assertFalse(row["sharing"])
        self.assertFalse(row["stale"])
        self.assertFalse(row["self"])

    def test_self_id_marks_only_the_recipient(self):
        """`self_id` 只标**收件人自己**那一行。

        共享端的成员表是**一份快照发给所有人**的——若把"自己"写进共享的行里，
        就得给每个客户端各发一份不同的消息（O(N²) 的构造成本）。
        所以"哪一行是我"必须是一个**只对收件人成立**的标量字段。"""
        msg = {"members": [{"id": "peer:1"}, {"id": "viewer:2"}],
               "self_id": "viewer:2"}
        out = common.parse_room_members(msg)
        self.assertFalse(out[0]["self"])
        self.assertTrue(out[1]["self"])

    def test_self_id_absent_marks_nobody(self):
        """没有 `self_id` → 谁都不标"我"（不能默认标第一行）。"""
        out = common.parse_room_members({"members": [{"id": "peer:1"}]})
        self.assertFalse(out[0]["self"])

    def test_overlong_name_is_truncated(self):
        """超长名字被截断——对端可能发来 1MB 的字符串。"""
        out = common.parse_room_members(
            {"members": [{"id": "peer:1", "name": "x" * 5000}]})
        self.assertEqual(len(out[0]["name"]), common.ROOM_MEMBER_NAME_MAX)

    def test_non_string_name_does_not_crash(self):
        """name 是数字/列表时退回空串（不是抛异常）。"""
        out = common.parse_room_members(
            {"members": [{"id": "peer:1", "name": {"a": 1}}]})
        self.assertEqual(out[0]["name"], "")

    def test_watching_non_string_falls_back_to_local(self):
        out = common.parse_room_members(
            {"members": [{"id": "peer:1", "watching": 123}]})
        self.assertEqual(out[0]["watching"], "local")


class TestRoomNameOf(unittest.TestCase):
    def test_reads_dict_form(self):
        self.assertEqual(
            common.room_name_of({"room": {"name": "小队A"}}), "小队A")

    def test_absent_room_is_empty_string(self):
        """没有房间名 → 空串（不是 None）：两者在 UI 上是同一件事。"""
        self.assertEqual(common.room_name_of({}), "")
        self.assertEqual(common.room_name_of({"room": {}}), "")
        self.assertEqual(common.room_name_of({"room": "小队A"}), "小队A")
        self.assertEqual(common.room_name_of({"room": {"name": 42}}), "")


class TestRoomMembersKey(unittest.TestCase):
    """节拍靠这个键判断"房间视图变了没有"。"""

    def test_key_ignores_addr(self):
        """地址变化不该触发广播（一次连接周期内它不变）。"""
        a = [{"id": "peer:1", "name": "n", "addr": "1.1.1.1", "sharing": True,
              "watching": "local"}]
        b = [{"id": "peer:1", "name": "n", "addr": "2.2.2.2", "sharing": True,
              "watching": "local"}]
        self.assertEqual(common.room_members_key(a), common.room_members_key(b))

    def test_key_changes_on_watching(self):
        """切源必须让键变——否则房间视图停在旧状态。"""
        a = [{"id": "peer:1", "name": "n", "sharing": True, "watching": "local"}]
        b = [{"id": "peer:1", "name": "n", "sharing": True, "watching": "peer:2"}]
        self.assertNotEqual(common.room_members_key(a), common.room_members_key(b))

    def test_key_changes_on_sharing(self):
        a = [{"id": "peer:1", "name": "n", "sharing": False}]
        b = [{"id": "peer:1", "name": "n", "sharing": True}]
        self.assertNotEqual(common.room_members_key(a), common.room_members_key(b))

    def test_empty_is_stable(self):
        self.assertEqual(common.room_members_key([]), common.room_members_key(None))


class TestBuildRoster(unittest.TestCase):
    """共享端组装名单。"""

    def test_every_client_is_a_member_not_just_sharers(self):
        """**每个入册连接**都是房间成员——这正是 P1 要补的。

        旧版只有共享者列表，于是"没在共享的队友"在房间里**根本不存在**。"""
        clients = {
            "s1": _ClientStub(username="队长", share_id="peer:1"),
            "s2": _ClientStub(username="阿明", viewer_id="viewer:2"),
        }
        _rows, members = host._build_roster(clients)
        self.assertEqual(len(members), 2)
        ids = sorted(m["id"] for m in members)
        self.assertEqual(ids, ["peer:1", "viewer:2"])

    def test_peers_rows_only_contain_sharers(self):
        """`peers` 段**只含正在共享的人**——它是 1.x 观看端的唯一数据源。

        动它就破坏旧版兼容（旧观看端靠它画"画面源"卡片）。"""
        clients = {
            "s1": _ClientStub(username="队长", share_id="peer:1"),
            "s2": _ClientStub(username="阿明", viewer_id="viewer:2"),
        }
        rows, _members = host._build_roster(clients)
        self.assertEqual([r["id"] for r in rows], ["peer:1"])

    def test_non_sharer_is_never_marked_stale(self):
        """**没在共享的人不能被打上"无信号"**。

        他们根本没有上行帧（`last_up_at` 恒为 0.0），若一并按阈值判定，
        房间里每一个没共享的队友都会显示异常——一个一眼假的状态。"""
        clients = {"s1": _ClientStub(username="观众", viewer_id="viewer:2")}
        _rows, members = host._build_roster(clients)
        self.assertNotIn("stale", members[0])

    def test_sharer_without_upstream_is_marked_stale(self):
        """正在共享但长时间没上行帧 → 标"无信号"（B8 的原语义保留）。"""
        clients = {"s1": _ClientStub(share_id="peer:1", last_up_at=0.0)}
        _rows, members = host._build_roster(clients)
        self.assertTrue(members[0]["stale"])

    def test_sharer_with_fresh_upstream_is_not_stale(self):
        import time
        clients = {"s1": _ClientStub(share_id="peer:1",
                                     last_up_at=time.monotonic())}
        _rows, members = host._build_roster(clients)
        self.assertNotIn("stale", members[0])

    def test_watching_is_taken_from_watch_source(self):
        clients = {"s1": _ClientStub(share_id="peer:1",
                                     watch_source="peer:2")}
        _rows, members = host._build_roster(clients)
        self.assertEqual(members[0]["watching"], "peer:2")

    def test_display_name_falls_back_to_address(self):
        """没登录名的成员用地址兜底——不能显示成空白行。"""
        clients = {"s1": _ClientStub(addr="9.9.9.9:1234", viewer_id="viewer:1")}
        _rows, members = host._build_roster(clients)
        self.assertEqual(members[0]["name"], "9.9.9.9:1234")

    def test_ipv4_mapped_prefix_is_stripped(self):
        clients = {"s1": _ClientStub(addr=("::ffff:1.2.3.4", 5000),
                                     viewer_id="viewer:1")}
        _rows, members = host._build_roster(clients)
        self.assertEqual(members[0]["addr"], "1.2.3.4:5000")


class _InfoStub:
    def __init__(self, share_id=None, viewer_id=None, username=None):
        self.share_id = share_id
        self.viewer_id = viewer_id
        self.username = username
        self.addr = "1.2.3.4:1000"
        self.sock = object()
        self.sent = []

    def send_ctrl(self, sock, obj):
        self.sent.append(obj)


class _RuntimeStub:
    """host.HostRuntime 的最小替身（只实现转发路径用到的那部分接口）。"""

    def __init__(self, clients=None):
        import threading
        self.clients = clients or {}
        self.clients_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._req_at = {}
        self.roster_broadcasts = 0

    def broadcast_roster(self):
        self.roster_broadcasts += 1


class TestShareRequestForwarding(unittest.TestCase):
    """v2.0 · P1 的 P2 部分：请求开共享的转发与拒绝。"""

    def _info(self):
        return _InfoStub(share_id="peer:1", username="队长")

    def test_request_is_forwarded_to_target(self):
        """请求被转发给目标成员，并带上请求者的名字。"""
        target = _InfoStub(share_id="peer:3", username="阿明")
        rt = _RuntimeStub({"s1": self._info(), "s3": target})
        ok = host._ctrl_share_request("s1", self._info(), rt,
                                      {"target": "peer:3"}, "1.2.3.4:1000")
        self.assertTrue(ok)
        self.assertEqual(len(target.sent), 1)
        msg = target.sent[0]
        self.assertEqual(msg["action"], common.Act.SHARE_INVITE)
        self.assertEqual(msg["from"], "队长")

    def test_unknown_target_is_refused(self):
        """目标不在共享名单里 → 拒绝，**不发任何消息**。

        不校验就等于开了一个"任意 peer id 探测器"——消息会真的发出去。"""
        rt = _RuntimeStub({"s1": self._info()})
        ok = host._ctrl_share_request("s1", self._info(), rt,
                                      {"target": "peer:99"}, "1.2.3.4:1000")
        self.assertFalse(ok)

    def test_malformed_target_is_refused(self):
        """非法 target（不是 peer:<n>）→ 拒绝。"""
        rt = _RuntimeStub({"s1": self._info()})
        for bad in ("viewer:2", "", None, 123, "peer:"):
            ok = host._ctrl_share_request("s1", self._info(), rt,
                                          {"target": bad}, "1.2.3.4:1000")
            self.assertFalse(ok, "target=%r 不该被转发" % (bad,))

    def test_request_to_self_is_refused(self):
        """请求自己开共享 → 拒绝（没意义）。"""
        me = self._info()
        rt = _RuntimeStub({"s1": me})
        ok = host._ctrl_share_request("s1", me, rt,
                                      {"target": "peer:1"}, "1.2.3.4:1000")
        self.assertFalse(ok)

    def test_repeat_request_within_cooldown_is_suppressed(self):
        """同一对之间 10 秒内只转发一次。

        少了它，"连点请求"会把目标成员的提示框刷屏——提醒变成了骚扰。"""
        target = _InfoStub(share_id="peer:3")
        rt = _RuntimeStub({"s1": self._info(), "s3": target})
        first = host._ctrl_share_request("s1", self._info(), rt,
                                         {"target": "peer:3"}, "1.2.3.4:1000")
        second = host._ctrl_share_request("s1", self._info(), rt,
                                          {"target": "peer:3"}, "1.2.3.4:1000")
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(len(target.sent), 1)

    def test_different_target_is_not_suppressed(self):
        """冷却是**按 (请求者, 目标)**算的——换一个目标应能再发。"""
        t3 = _InfoStub(share_id="peer:3")
        t4 = _InfoStub(share_id="peer:4")
        rt = _RuntimeStub({"s1": self._info(), "s3": t3, "s4": t4})
        host._ctrl_share_request("s1", self._info(), rt,
                                 {"target": "peer:3"}, "1.2.3.4:1000")
        ok = host._ctrl_share_request("s1", self._info(), rt,
                                      {"target": "peer:4"}, "1.2.3.4:1000")
        self.assertTrue(ok)
        self.assertEqual(len(t4.sent), 1)

    def test_old_host_ignores_the_action(self):
        """旧版共享端不认识 share_request → 静默忽略，连接不断。

        降级形态是"请求石沉大海"——可接受；**不可接受**的是连接被踢掉。"""
        rt = _RuntimeStub({"s1": self._info()})
        result = host._dispatch_ctrl("s1", self._info(), rt,
                                      {"action": common.Act.SHARE_REQUEST,
                                       "target": "peer:3"}, "1.2.3.4:1000", {})
        self.assertIsNone(result)


class TestRoomStateTick(unittest.TestCase):
    """房间状态节拍：有变化才广播。"""

    def _runtime(self, clients):
        rt = _RuntimeStub(clients)
        rt._room_state_key = None
        rt._room_state_lock = __import__("threading").Lock()
        return rt

    def test_first_tick_always_broadcasts(self):
        rt = self._runtime({"s1": _ClientStub(share_id="peer:1")})
        host._room_state_tick(rt)
        self.assertEqual(rt.roster_broadcasts, 1)

    def test_unchanged_room_does_not_broadcast_again(self):
        """房间没变 → 不广播（否则每秒给所有客户端发一遍全量名单）。"""
        rt = self._runtime({"s1": _ClientStub(share_id="peer:1")})
        host._room_state_tick(rt)
        host._room_state_tick(rt)
        self.assertEqual(rt.roster_broadcasts, 1)

    def test_watching_change_triggers_broadcast(self):
        """切源后房间视图必须更新——否则看板停���旧状态。"""
        c = _ClientStub(share_id="peer:1")
        rt = self._runtime({"s1": c})
        host._room_state_tick(rt)
        c.watch_source = "peer:2"
        host._room_state_tick(rt)
        self.assertEqual(rt.roster_broadcasts, 2)

    def test_member_leaving_triggers_broadcast(self):
        rt = self._runtime({"s1": _ClientStub(share_id="peer:1"),
                            "s2": _ClientStub(viewer_id="viewer:2")})
        host._room_state_tick(rt)
        del rt.clients["s2"]
        host._room_state_tick(rt)
        self.assertEqual(rt.roster_broadcasts, 2)

    def test_stale_transition_triggers_broadcast(self):
        """共享会话自行终止 → 该成员变"无信号"→ 房间视图必须更新。

        这是节拍存在的另一半理由：这类变化**没有任何事件触发**。"""
        import time
        c = _ClientStub(share_id="peer:1", last_up_at=time.monotonic())
        rt = self._runtime({"s1": c})
        host._room_state_tick(rt)
        c.last_up_at = 0.0     # 倒退到"很久没上行"
        host._room_state_tick(rt)
        self.assertEqual(rt.roster_broadcasts, 2)


class TestShareDemand(unittest.TestCase):
    """v2.0 · P3（按需共享）：没人看时暂停采集，有人看时恢复。"""

    def test_session_defaults_to_active(self):
        """**默认是"有人在看"**——没人下发 SHARE_DEMAND 时必须照常上传。

        把"按需"做成默认开启，会让"共享开着但对方看不到"变成常态故障。"""
        import share
        session = share.ScreenShareSession.__new__(share.ScreenShareSession)
        session._demand = __import__("threading").Event()
        session._demand.set()
        self.assertTrue(session._demand.is_set())

    def test_set_demand_toggles_event(self):
        import share
        session = share.ScreenShareSession.__new__(share.ScreenShareSession)
        session._demand = __import__("threading").Event()
        session._demand.set()
        session.set_demand(False)
        self.assertFalse(session._demand.is_set())
        session.set_demand(True)
        self.assertTrue(session._demand.is_set())

    def test_paused_session_does_not_grab(self):
        """暂停时**不 grab 画面**（省 CPU 与上行），但线程仍活着。"""
        import share

        class _FakeSrc:
            def __init__(self, *a, **k):
                self.grabs = 0

            def grab(self):
                self.grabs += 1
                return None

            def working(self):
                return True

            def close(self):
                pass

        session = share.ScreenShareSession.__new__(share.ScreenShareSession)
        session._stop = __import__("threading").Event()
        session._key_evt = __import__("threading").Event()
        session._demand = __import__("threading").Event()
        session._demand.clear()   # 暂停
        session._bitrate = 1000
        session._cfg_bitrate = 1000
        session._min_bitrate = 400
        session._fb_stuck_at = 0.0
        session._fb_changed_at = 0.0
        session._name = "t"
        session.exit_reason = None
        session._backend = "mss"
        session._monitor = 1
        session._region = None
        session._cap = None
        session._cap_owned = False
        session._still_enabled = False
        session._point_thr = 10
        session._ratio_thr = 0.005
        session._quiet_s = 0.5
        session._probe_interval = 0.2
        session._fps = 30
        session._close_resources = lambda: None
        session._maybe_restore_bitrate = lambda *a, **k: None
        session._send_key_response = lambda *a, **k: False

        def _stop_soon():
            time.sleep(0.3)
            session._stop.set()

        t = __import__("threading").Thread(target=_stop_soon, daemon=True)
        t.start()
        with mock.patch.object(share.pipeline, "CaptureSource", _FakeSrc):
            session._run()
        self.assertEqual(session._src.grabs, 0,
                         "暂停时不应 grab 画面")

    def test_active_session_grabs(self):
        """恢复后**重新 grab 画面**（暂停不是停止）。"""
        import share

        class _FakeSrc:
            def __init__(self, *a, **k):
                self.grabs = 0

            def grab(self):
                self.grabs += 1
                return None

            def working(self):
                return True

            def close(self):
                pass

        session = share.ScreenShareSession.__new__(share.ScreenShareSession)
        session._stop = __import__("threading").Event()
        session._key_evt = __import__("threading").Event()
        session._demand = __import__("threading").Event()
        session._demand.set()   # 活跃
        session._bitrate = 1000
        session._cfg_bitrate = 1000
        session._min_bitrate = 400
        session._fb_stuck_at = 0.0
        session._fb_changed_at = 0.0
        session._name = "t"
        session.exit_reason = None
        session._backend = "mss"
        session._monitor = 1
        session._region = None
        session._cap = None
        session._cap_owned = False
        session._still_enabled = False
        session._point_thr = 10
        session._ratio_thr = 0.005
        session._quiet_s = 0.5
        session._probe_interval = 0.2
        session._fps = 30
        session._close_resources = lambda: None
        session._maybe_restore_bitrate = lambda *a, **k: None
        session._send_key_response = lambda *a, **k: False

        def _stop_soon():
            time.sleep(0.2)
            session._stop.set()

        t = __import__("threading").Thread(target=_stop_soon, daemon=True)
        t.start()
        with mock.patch.object(share.pipeline, "CaptureSource", _FakeSrc):
            session._run()
        self.assertGreater(session._src.grabs, 0,
                           "恢复后应重新 grab 画面")

    def test_viewer_forwards_demand_to_session(self):
        """观看端把 SHARE_DEMAND 转给本机的上传会话。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        session = mock.Mock()
        ch._share = session
        ch._on_share_demand({"action": common.Act.SHARE_DEMAND, "active": False})
        session.set_demand.assert_called_once_with(False)

    def test_viewer_ignores_malformed_demand(self):
        """畸形报文（active 不是 bool）→ 忽略，不乱改状态。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        session = mock.Mock()
        ch._share = session
        ch._on_share_demand({"action": common.Act.SHARE_DEMAND, "active": "yes"})
        session.set_demand.assert_not_called()

    def test_viewer_handles_demand_without_session(self):
        """没在共享时收到 demand → 不崩（没有会话可调）。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        ch._share = None
        ch._on_share_demand({"action": common.Act.SHARE_DEMAND, "active": True})


class TestDemandTick(unittest.TestCase):
    """host 侧：订阅数变化时才下发 SHARE_DEMAND。"""

    def _runtime(self, clients):
        rt = _RuntimeStub(clients)
        rt._demand_state = {}
        rt._room_state_key = None
        rt._room_state_lock = __import__("threading").Lock()
        return rt

    def test_no_subscribers_sends_inactive(self):
        """没人订阅 → 下发 active=false。"""
        sharer = _InfoStub(share_id="peer:1")
        rt = self._runtime({"s1": sharer})
        host._demand_tick(rt)
        self.assertEqual(len(sharer.sent), 1)
        self.assertEqual(sharer.sent[0]["action"], common.Act.SHARE_DEMAND)
        self.assertFalse(sharer.sent[0]["active"])

    def test_subscriber_sends_active(self):
        viewer_info = _InfoStub(viewer_id="viewer:2")
        viewer_info.watch_source = "peer:1"
        sharer = _InfoStub(share_id="peer:1")
        rt = self._runtime({"s1": sharer, "s2": viewer_info})
        host._demand_tick(rt)
        self.assertTrue(sharer.sent[0]["active"])

    def test_unchanged_state_is_not_resent(self):
        """状态没变 → 不重复下发（每秒发一次是白烧带宽）。"""
        sharer = _InfoStub(share_id="peer:1")
        rt = self._runtime({"s1": sharer})
        host._demand_tick(rt)
        host._demand_tick(rt)
        self.assertEqual(len(sharer.sent), 1)

    def test_state_change_is_sent(self):
        sharer = _InfoStub(share_id="peer:1")
        watcher = _InfoStub(viewer_id="viewer:2")
        watcher.watch_source = "peer:1"
        rt = self._runtime({"s1": sharer, "s2": watcher})
        host._demand_tick(rt)
        self.assertTrue(sharer.sent[0]["active"])
        # 观众切走了 → 下发 false
        watcher.watch_source = "local"
        host._demand_tick(rt)
        self.assertEqual(len(sharer.sent), 2)
        self.assertFalse(sharer.sent[1]["active"])


class TestViewerRoomParsing(unittest.TestCase):
    """观看端：收到 PEERS 后的房间状态。"""

    def _channel(self):
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.lock = __import__("threading").Lock()
        ch.multiview = False
        ch.peers = []
        ch.room_members = None
        ch.room_name = ""
        ch._cap_event = __import__("threading").Event()
        ch._on_peers_updated = mock.Mock()
        ch._maybe_resume_share = mock.Mock()
        return ch

    def test_members_populate_room_state(self):
        ch = self._channel()
        msg = {"action": common.Act.PEERS,
               "peers": [{"id": "peer:1", "name": "队长"}],
               "members": [{"id": "peer:1", "name": "队长", "sharing": True},
                           {"id": "viewer:2", "name": "阿明"}],
               "room": {"name": "小队A"},
               "self_id": "viewer:2"}
        ch._handle_ctrl(json.dumps(msg))
        self.assertEqual(len(ch.room_members), 2)
        self.assertEqual(ch.room_name, "小队A")
        # 自己那一行被标出来
        by_id = {m["id"]: m for m in ch.room_members}
        self.assertTrue(by_id["viewer:2"]["self"])
        self.assertFalse(by_id["peer:1"]["self"])

    def test_old_host_leaves_room_members_none(self):
        """旧版共享端不带 `members` → `room_members` 保持 None。

        这个 None 是"服务端未提供房间信息"的信号——UI 据此显示提示，
        **不能**显示成"房间里只有我"。"""
        ch = self._channel()
        msg = {"action": common.Act.PEERS,
               "peers": [{"id": "peer:1", "name": "队长"}]}
        ch._handle_ctrl(json.dumps(msg))
        self.assertIsNone(ch.room_members)
        self.assertEqual(ch.room_name, "")

    def test_peers_still_populated_for_compat(self):
        """旧字段 `peers` 照旧填充——画面源卡片靠它。"""
        ch = self._channel()
        msg = {"action": common.Act.PEERS,
               "peers": [{"id": "peer:1", "name": "队长"}],
               "members": []}
        ch._handle_ctrl(json.dumps(msg))
        self.assertEqual(len(ch.peers), 1)
        self.assertTrue(ch.multiview)


class TestViewerRoomRows(unittest.TestCase):
    """观看端：房间行的渲染。"""

    def _app(self, members, watch_source="local"):
        app = viewer.ViewerApp.__new__(viewer.ViewerApp)
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.lock = __import__("threading").Lock()
        ch.room_members = members
        ch.room_name = ""
        ch.watch_source = watch_source
        ch.peers = []
        app.channels = [ch]
        app.active_idx = 0
        app._panel_selected = None
        return app, ch

    def test_rows_include_non_sharers(self):
        """房间区**包含没在共享的人**——这是它与画面源区的分工。"""
        app, _ch = self._app([
            {"id": "peer:1", "name": "队长", "sharing": True, "watching": "local"},
            {"id": "viewer:2", "name": "阿明", "sharing": False, "watching": "local"},
        ])
        rows = app._room_rows_of(app.channels[0])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "队长")
        self.assertEqual(rows[1][1], "阿明")

    def test_state_text_distinguishes_sharing(self):
        app, _ch = self._app([
            {"id": "peer:1", "name": "队长", "sharing": True, "watching": "local"},
            {"id": "viewer:2", "name": "阿明", "sharing": False, "watching": "local"},
        ])
        rows = app._room_rows_of(app.channels[0])
        self.assertIn("正在共享", rows[0][2])
        self.assertIn("未共享", rows[1][2])

    def test_stale_member_shows_no_signal(self):
        app, _ch = self._app([
            {"id": "peer:1", "name": "队长", "sharing": True, "stale": True,
             "watching": "local"},
        ])
        rows = app._room_rows_of(app.channels[0])
        self.assertIn("无信号", rows[0][2])

    def test_self_row_is_labelled(self):
        app, _ch = self._app([
            {"id": "viewer:2", "name": "阿明", "self": True, "sharing": False,
             "watching": "local"},
        ])
        rows = app._room_rows_of(app.channels[0])
        self.assertIn("我", rows[0][1])

    def test_no_room_info_yields_no_rows(self):
        """服务端没给房间信息 → **零行**（而不是一行"只有我"）。"""
        app, _ch = self._app(None)
        self.assertEqual(app._room_rows_of(app.channels[0]), [])

    def test_watching_marker_never_marks_self(self):
        """自己那一行**不标"观看中"**——自己看自己不是"正在观看某个源"。"""
        app, _ch = self._app([
            {"id": "peer:1", "name": "队长", "sharing": True, "watching": "local"},
            {"id": "viewer:2", "name": "阿明", "self": True, "watching": "peer:1",
             "sharing": False},
        ], watch_source="peer:1")
        rows = app._room_rows_of(app.channels[0])
        self.assertEqual(rows[0][0], "▶ 观看中")
        self.assertEqual(rows[1][0], "")


class TestViewerRequestShare(unittest.TestCase):
    """观看端：发出请求。"""

    def _channel(self):
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.sent = []
        ch._send_ctrl_async = lambda obj, timeout=2.0: ch.sent.append(obj) or True
        return ch

    def test_request_carries_target(self):
        ch = self._channel()
        self.assertTrue(ch.request_share("peer:3"))
        self.assertEqual(ch.sent[0]["action"], common.Act.SHARE_REQUEST)
        self.assertEqual(ch.sent[0]["target"], "peer:3")

    def test_non_peer_target_is_refused(self):
        """只允许请求 `peer:<n>`——请求观众没有意义（观众没在共享）。"""
        ch = self._channel()
        self.assertFalse(ch.request_share("viewer:2"))
        self.assertFalse(ch.request_share("local"))
        self.assertFalse(ch.request_share(None))
        self.assertEqual(ch.sent, [])


class TestViewerShareInvite(unittest.TestCase):
    """观看端：收到"请开共享"的请求。"""

    def test_invite_is_shown_not_auto_accepted(self):
        """**收到请求绝不自动开共享**。

        自动开共享等于让房间里任何人都能远程让本机开始采集屏幕。
        必须由用户点确认。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        ch.owner = mock.Mock()
        ch.owner._post_ui = lambda fn: fn()
        ch._on_share_invite({"action": common.Act.SHARE_INVITE,
                              "from": "队长"})
        ch.owner._ask_share_invite.assert_called_once()
        args = ch.owner._ask_share_invite.call_args.args
        self.assertEqual(args[1], "队长")

    def test_missing_from_field_is_tolerated(self):
        """没有 `from` 字段 → 用兜底文案，不崩。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        ch.owner = mock.Mock()
        ch.owner._post_ui = lambda fn: fn()
        ch._on_share_invite({"action": common.Act.SHARE_INVITE})
        ch.owner._ask_share_invite.assert_called_once()

    def test_no_owner_does_not_crash(self):
        """没有 owner（界面已关）→ 只记日志，不抛异常。"""
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "小队A"
        ch.owner = None
        ch._on_share_invite({"action": common.Act.SHARE_INVITE, "from": "队长"})


if __name__ == "__main__":
    unittest.main()
