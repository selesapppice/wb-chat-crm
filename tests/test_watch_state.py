from app import watch_state


def test_cold_cabinet_is_throttled_and_hot_cabinet_runs_every_round():
    watch_state.reset()
    now = 1000.0
    assert watch_state.should_run("chats", "a", 120, 600, now)
    watch_state.mark_run("chats", "a", now)
    assert not watch_state.should_run("chats", "a", 120, 600, now + 20)
    assert watch_state.should_run("chats", "a", 120, 600, now + 600)

    watch_state.mark_watched(["a"], now + 30)
    assert watch_state.should_run("chats", "a", 120, 600, now + 40)
    assert not watch_state.is_hot("a", 120, now + 30 + 121)
    watch_state.reset()


def test_watch_parameter_is_sanitised():
    assert watch_state.parse_watch("a,b,,x" + "y" * 101) == ["a", "b"]
    assert len(watch_state.parse_watch(",".join(str(i) for i in range(80)))) == 50
