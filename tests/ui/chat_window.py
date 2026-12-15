"""Window steps for the redone chat page. NOT wired into run.py or STEPS, and never run.

Each function takes the same `ui` the milestone steps take and uses only its existing methods. They are
written so the main session can wire them in after a human has read them; until then nothing imports
them but the static check in checks.py (which only reads this file's selectors).

Proposed wiring, in run.py `scenarios()` and runtime.py `STEPS` (one name each, no dependencies):
    chat-1  要你定卡无预选        chat_window.decision_needs_a_pick(ui, bot)       after m1-7
    chat-2  停止键与发送键并存    chat_window.stop_beside_send(ui, bot)            after m1-5
    chat-3  无待定时的要你定页    chat_window.decisions_page_when_none_pending(ui, bot)  after chat-1
`decision_needs_a_pick` ends by answering through `ui.answer`, so it needs the answer() fix first.
"""
from runtime import CheckFailed, require, wait_for


def decision_needs_a_pick(ui, bot):
    """The card starts with nothing chosen: submit cannot be pressed until the reader picks one.

    A recommendation is shown as a tag on its option; it is not a pick."""
    ui.ready(bot)
    context = 'UI无预选测试：先做 A 还是 B'
    code, decision = ui.service.request('POST', '/v1/decisions',
                                        {'context': context, 'options': ['A', 'B'], 'recommend': 'A'})
    require(code == 201, '无预选测试的决定未建成')
    ui.press('decisions')
    ui.wait_text(context, label='决定卡出现')
    submit = f"decision-{decision['id']}-submit"
    node = wait_for(lambda: ui.element(submit), '提交键出现')
    require(node.get('enabled') is False, '没点选项前提交键就可按：卡被预选了')
    require(ui.contains('推荐'), '推荐选项缺少「推荐」标记')
    ui.press(f"decision-{decision['id']}-option-1")
    wait_for(lambda: (current := ui.element(submit)) and current.get('enabled') is not False,
             '点了选项后提交键仍不可按')
    ui.answer(decision, 1)
    answered = ui.decision(context)
    require(answered['answer'] == 'B', '答复应是点选的 B，不是被推荐的 A')
    return '要你定卡无预选：点选前提交键不可按，点选后可按并按所点的选项提交。'


def stop_beside_send(ui, bot):
    """While a turn runs the stop button and the send button are two controls; stop leaves with the turn."""
    ui.ready(bot)
    turn = ui.send('UI持续')
    ui.wait_text('旧轮')
    wait_for(lambda: ui.visible_owned(turn), '停止键带本轮会话与回合标识且可按', 8)
    send = ui.element('conversation-send')
    require(send is not None, '回合运行时发送键不见了：停止键占了它的位置')
    require(send.get('enabled') is False, '回合运行时发送键应不可按')
    ui.stop_turn(turn)
    wait_for(lambda: ui.turn_state(turn) in ('interrupted', 'failed'), '旧轮打断后以非成功结清')
    stopped = wait_for(lambda: ui.ax.call('check_owned_turn', session_id=turn.session_id,
                                          turn_id=turn.id).get('ok') is not True, '回合结束后停止键仍在')
    require(stopped, '回合结束后停止键仍在')
    return '运行时停止键与发送键并存；打断后停止键随回合消失。'


def decisions_page_when_none_pending(ui, bot):
    """With nothing pending, 「要你定」 opens the full page; both tabs are there and 已定 keeps the record."""
    ui.ready(bot)
    pending = [d for d in ui.service.get('/v1/decisions')['items'] if d['state'] == 'open']
    if pending:
        raise CheckFailed('前置不成立：仍有待定决定')
    ui.press('decisions')
    wait_for(lambda: ui.element('decisions-tab-open') and ui.element('decisions-tab-settled'),
             '无待定时整页应有待定与已定两个页签')
    ui.press('decisions-tab-settled')
    ui.wait_text('你答：', label='已定页保留答复记录')
    ui.press('decisions-tab-open')
    return '无待定决定时进整页：两个页签都在，已定页有「你答：」记录。'
