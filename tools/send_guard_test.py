"""Windows 回归检查。运行 python -m tools.send_guard_test，不写剪贴板或模拟真实按键。"""
from pathlib import Path
from types import SimpleNamespace

from src.win32 import input_sim as sim, window_helper as wh


def main():
    events = []
    sim.clipboard.write_files = lambda paths: events.append("write")
    sim.clipboard.clipboard_sequence_number = lambda: 1
    sim.release_lingering_modifiers = lambda: []
    sim._send_combo = lambda *args: events.append("paste")
    sim.send_shortcut_key = lambda key: events.append(key)
    wh.is_window = lambda handle: handle > 0
    wh.check_ui_access = lambda handle: SimpleNamespace(ok=allowed, message="denied")
    wh.restore_foreground = lambda *args, **kwargs: False
    wh.get_foreground_window = lambda: foreground
    wh.own_process_id = lambda: 10
    wh.get_window_process_id = lambda handle: {333: 22, 444: 33, 555: 10}.get(handle, 0)

    def run(pid=22, **options):
        return sim.send_sticker_file(
            Path(__file__), target_hwnd=333, target_pid=pid,
            paste_to_send_delay_ms=0, **options,
        )

    def expect_cancel(**options):
        try:
            run(**options)
        except RuntimeError:
            return
        raise AssertionError("未停止向已失效的窗口发送按键")

    for foreground, allowed in [(333, False), (444, True), (555, True)]:
        expect_cancel()
    foreground = 333
    expect_cancel(pid=999)
    assert not events

    def switch_after_paste(*args):
        nonlocal foreground
        foreground = 444
        events.append("paste")

    sim._send_combo = switch_after_paste
    expect_cancel()
    assert events == ["write", "paste"]
    foreground = 333
    sim._send_combo = lambda *args: events.append("paste")
    assert run().sent and events[-1] == "Enter"
    assert not run(send_shortcut="none").sent and events[-1] == "paste"
    assert not run(action="paste_only").sent and events[-1] == "paste"


if __name__ == "__main__":
    main()
