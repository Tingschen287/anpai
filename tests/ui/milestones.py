"""M2 assertions through the single window and read-back through isolated HTTP."""
from pathlib import Path
import re

from fake_work import ARTIFACT, HANDOFFS, NOTES, TITLES
from runtime import CheckFailed, require, wait_for

BOT_FIELDS = {'bot-name': 'name', 'bot-studio': 'studio', 'bot-brief': 'brief'}
EDITABLE_EXECUTOR_FIELDS = ('cli', 'model', 'effort')
BOARD_LABELS = {'new': '待开始', 'running': '进行中', 'pending': '待验收', 'waiting': '等待中', 'done': '已完成',
                'unknown': '状态不明', 'dropped': '已取消'}
EFFORT_LABELS = {'low': '低', 'medium': '中', 'high': '高', 'xhigh': '更高', 'max': '最高'}
# The old whole-sentence check is still recognised; hints under single boxes are the current form.
BOT_FORM_VALIDATION = '请填写名称、说明、工作目录和执行者；目录须在服务工作区内'
FIELD_HINTS = {'起个名字': 'bot-name', '选一个工作目录': 'bot-studio', '工作目录要在工作空间里面': 'bot-studio',
               '写几句这位员工负责什么': 'bot-brief'}
ROW_HINTS = {'选一个执行者': 'cli', '填一个模型': 'model', '选一档思考程度': 'effort'}
BOT_FORM_LABELS = (BOT_FORM_VALIDATION, *FIELD_HINTS, *ROW_HINTS)
# The boxes the new-bot form is filled in, in the order the form reads them.
STAFF_FORM_FIELDS = {'bot-name': '名称', 'bot-studio': '工作目录', 'bot-brief': '说明'}
# The type popup carries the current pick's own identifier once a pick is set.
ROLE_POPUP_IDS = ('bot-role', 'bot-role-lead', 'bot-role-worker', 'bot-role-reviewer')
MISSING_WORK = '界面没有这个入口：活详情收尾（结案仍由主管会话办理）'


def staff_field_name(identifier):
    """Name a box for a failure message: the box and its label only, never the text typed in it."""
    if identifier in STAFF_FORM_FIELDS:
        return STAFF_FORM_FIELDS[identifier]
    found = re.fullmatch(r'bot-executor-(\d+)-(?:cli|model)', identifier or '')
    if found:
        return '执行者 %d 的%s' % (int(found.group(1)) + 1, '命令行' if identifier.endswith('cli') else '模型')
    return '未知字段'


def check_staff_fields(ui, fields):
    """Before saving, every box must still read back this round's text; a miss names that box."""
    for identifier, text in fields:
        wait_for(lambda: ui.value_is(identifier, text),
                 '保存前员工表单字段与本轮输入不一致：' + staff_field_name(identifier), 8)


def open_role_menu(ui):
    """Open the type popup; which identifier it carries depends on the pick it now shows."""
    for identifier in ROLE_POPUP_IDS:
        try:
            ui.press(identifier, timeout=5)
            return
        except CheckFailed:
            continue
    raise CheckFailed('找不到员工类型选择器')


def choose_effort(ui, index, level):
    """Press one of the five thinking-level steps; the box reads back its Chinese name."""
    ui.press(f'bot-executor-{index}-effort-{level}')


def named_bot(service, name):
    matches = [bot for bot in service.get('/v1/bots')['items'] if bot['name'] == name]
    require(len(matches) <= 1, '重复保存生成了多个同名 bot')
    return matches[0] if matches else None


def created_bot(ui, name):
    saved = named_bot(ui.service, name)
    if saved is not None:
        return saved

    sheet_by_node, saves, validation_errors, fields = [], set(), set(), {}
    nodes = ui.nodes(BOT_FORM_LABELS)
    for index, row in enumerate(nodes):
        parent = row.get('parent')
        sheet = sheet_by_node[parent] if type(parent) is int and 0 <= parent < index else None
        if row.get('role') == 'AXSheet':
            sheet = index
        sheet_by_node.append(sheet)
        if sheet is None:
            continue
        identifier = row.get('id')
        if identifier == 'bot-save':
            saves.add(sheet)
        if identifier in BOT_FIELDS or re.fullmatch(r'bot-executor-\d+-(?:cli|model|effort)', identifier or ''):
            fields.setdefault(sheet, []).append((identifier, parent))
        if row.get('role') == 'AXStaticText':
            for label, hit in zip(BOT_FORM_LABELS, row.get('matches') or ()):
                if hit and hint_belongs(label, row, fields.get(sheet, []), nodes, index, sheet):
                    validation_errors.add(sheet)
    require(not saves & validation_errors, '新建员工表单校验拒绝保存：框下出现了提示')
    return None


def ancestors(nodes, index):
    """Indexes from the node itself up to the root."""
    chain = []
    while type(index) is int and 0 <= index < len(nodes) and index not in chain:
        chain.append(index)
        index = nodes[index].get('parent')
    return chain


def row_hint_belongs(nodes, hint, kind, sheet):
    """True when the hint sits in the same row group as that row's own `kind` box, and nowhere wider.

    The smallest group holding both must be inside the sheet and hold boxes of one executor row only."""
    hint_chain = ancestors(nodes, hint)
    for field, node in enumerate(nodes):
        found = re.fullmatch(rf'bot-executor-(\d+)-{kind}', node.get('id') or '')
        if not found:
            continue
        common = [i for i in ancestors(nodes, field)[1:] if i in hint_chain]
        if not common or common[0] == sheet or nodes[common[0]].get('role') == 'AXSheet':
            continue
        rows = {re.fullmatch(r'bot-executor-(\d+)-.*', other.get('id') or '')
                for j, other in enumerate(nodes) if common[0] in ancestors(nodes, j)[1:]}
        if {m.group(1) for m in rows if m} == {found.group(1)}:
            return True
    return False


def hint_belongs(label, row, fields, nodes, index, sheet):
    """A hint counts only under its own box: the nearest earlier box is the one it is written for."""
    if label == BOT_FORM_VALIDATION:
        return True
    if label in FIELD_HINTS:
        return bool(fields) and fields[-1] == (FIELD_HINTS[label], row.get('parent'))
    return row_hint_belongs(nodes, index, ROW_HINTS[label], sheet)


def chosen_effort(ui, index):
    """Chinese name shown for the row's step group; read with the existing snapshot, exact match."""
    labels = tuple(EFFORT_LABELS.values())
    for row in ui.nodes(labels):
        if row.get('id') == f'bot-executor-{index}-effort':
            shown = [label for label, hit in zip(labels, row.get('matches') or ()) if hit]
            return shown[0] if len(shown) == 1 else None
    return None


def check_effort_steps(ui, executors):
    for index, executor in enumerate(executors):
        expected = EFFORT_LABELS[executor['effort']]
        actual = chosen_effort(ui, index)
        require(actual == expected,
                f'重启后执行者 {index + 1} 思考档位一致性检查失败，应为{expected}，'
                f'实际为{actual or "AX 未读到唯一档位"}')


def m2_staff(ui):
    service = ui.service
    require(ui.element('section-staff') is None, '员工入口未显示')
    created = {}
    for role, label in (('supervisor', '主管'), ('worker', '执行员'), ('reviewer', '验收员')):
        ui.press('bot-add')
        # Form headings lack identifiers; field actions use their identifiers.
        ui.wait_text('招人', label='招人表单')
        if role != 'supervisor':
            open_role_menu(ui)
            ui.press(f'bot-role-{role}', title=label)
        name = 'UI新建' + label
        # Boxes are typed in the order the form reads: name, working folder, note, then the row.
        ui.set('bot-name', name)
        ui.set('bot-studio', 'ui')
        ui.set('bot-brief', 'ui/brief.md')
        ui.set('bot-executor-0-cli', 'fake')
        ui.set('bot-executor-0-model', 'fixture')
        choose_effort(ui, 0, 'low')
        boxes = [('bot-name', name), ('bot-studio', 'ui'), ('bot-brief', 'ui/brief.md'),
                 ('bot-executor-0-cli', 'fake'), ('bot-executor-0-model', 'fixture')]
        if role == 'worker':
            ui.press('bot-executor-add')
            ui.set('bot-executor-1-cli', 'fake')
            ui.set('bot-executor-1-model', 'fixture-fallback')
            choose_effort(ui, 1, 'low')
            boxes += [('bot-executor-1-cli', 'fake'), ('bot-executor-1-model', 'fixture-fallback')]
        # Every box must still hold this round's text before the save is pressed.
        check_staff_fields(ui, boxes)
        ui.press('bot-save')
        attempt = '新建' + label + '第二次保存：'
        try:
            second = ui.press_once('bot-save')
        except (OSError, RuntimeError):
            ui.notes.append(attempt + 'AX 请求无回执')
            raise
        if second.get('ok'):
            click = 'AX 已接受点击'
        elif second.get('error') == 'ELEMENT_UNAVAILABLE':
            click = '保存控件已关闭或禁用'
        else:
            click = 'AX 点击失败'
        ui.notes.append(attempt + click)
        saved = wait_for(lambda: created_bot(ui, name), 'HTTP 读回新建 bot')
        require(saved['type'] == role and saved['version'] == 1 and saved['studio'] == 'ui'
                and saved['brief'] == 'ui/brief.md', '新建 bot 类型、版本、工作目录和说明')
        expected = [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}]
        if role == 'worker':
            expected.append({'cli': 'fake', 'model': 'fixture-fallback', 'effort': 'low'})
        require(saved['executors'] == expected, '新建 bot 执行者和顺序')
        wait_for(lambda: not ui.element('bot-save'), '新建表单关闭')
        wait_for(lambda: ui.element('lead-' + saved['id']), '新建 bot 在对话栏可见')
        created[role] = saved

    original = created['worker']
    ui.ready(original)
    old_turn = ui.send('UI编辑前执行')
    ui.reply(old_turn, 'UI-OK')
    wait_for(lambda: ui.turn_state(old_turn) == 'succeeded', '编辑前 fake 回合实际运行并成功')

    def old_binding():
        session = next((s for s in ui.bot_sessions(original) if s['id'] == old_turn.session_id), None)
        require(session is not None and session['bot_version'] == original['version']
                and session['cli'] == 'fake' and ui.turn_state(old_turn) == 'succeeded',
                '实际执行的旧会话仍绑定原 bot 版本')

    old_binding()
    ui.press('bot-edit')
    ui.wait_text('修改' + original['name'], label='修改表单')
    ui.set('bot-name', 'UI改名执行')
    choose_effort(ui, 0, 'medium')
    check_staff_fields(ui, [('bot-name', 'UI改名执行')])
    ui.press('bot-save')
    edited = wait_for(lambda: named_bot(service, 'UI改名执行'), 'HTTP 读回改名后的 bot')
    expected = {**original, 'name': 'UI改名执行', 'version': original['version'] + 1,
                'executors': [{**original['executors'][0], 'effort': 'medium'}, *original['executors'][1:]]}
    require(edited == expected, '仅名称、首执行者的思考程度及版本可变')
    old_binding()
    wait_for(lambda: not ui.element('bot-save'), '修改表单关闭')

    service.stop()
    service.start()
    for bot in (created['supervisor'], edited, created['reviewer']):
        require(service.get('/v1/bots/' + bot['id']) == bot, '重启后端后 bot 完整回读一致')
    old_binding()
    ui.lead(edited)
    ui.wait_text(edited['name'], label='重启后改名仍显示')
    ui.press('bot-edit')
    wait_for(lambda: ui.element('bot-name', action='set'), '重启后重新打开设置')
    for field, key in BOT_FIELDS.items():
        values = [edited[key]]
        if key == 'studio':
            directory = service.workspace / edited[key]
            values.append(str(directory))
            tmp = Path('/tmp')
            tmp_real = tmp.resolve()
            if directory.is_relative_to(tmp_real):
                values.append(str(tmp / directory.relative_to(tmp_real)))
        require(ui.value_is(field, *values), '重启后字段读回一致：' + field)
    for index, executor in enumerate(edited['executors']):
        for field in EDITABLE_EXECUTOR_FIELDS:
            if field != 'effort':
                require(ui.value_is(f'bot-executor-{index}-{field}', executor[field]), '重启后执行者各字段及顺序一致')
    check_effort_steps(ui, edited['executors'])

    # Syntactically valid CLI name with no configured connector. Never launch it.
    invalid = 'anpai-ui-unavailable'
    ui.set('bot-executor-0-cli', invalid)
    ui.press('bot-save')

    def invalid_outcome():
        if service.get('/v1/bots/' + edited['id']) != edited:
            return 'saved'
        if ui.element('bot-save') and ui.contains(f'执行者 {invalid} 未注册'):
            return 'rejected'
        return None

    outcome = wait_for(invalid_outcome, '保存不可用执行器后出现具体原因或写入被发现')
    require(outcome == 'rejected', '已验证对话栏创建、修改、保留字段及服务重启；产品保存了未配置的执行器')
    ui.press('bot-cancel')
    ui.press('bot-discard')
    wait_for(lambda: ui.element('bot-save') is None, '放弃改动后员工设定已关闭')
    require(service.get('/v1/bots/' + edited['id']) == edited, '拒绝后 bot 版本及完整配置保持不变')
    return '部分：对话栏验证三种角色创建与去重、实跑旧会话的版本、字段保留及服务重启；未注册执行者保存被拒且版本与配置保持。App 重开由 owner 试用。'


def board_state(ui, tasks):
    """Match each card to its status heading by parent or horizontal position."""
    labels = list(BOARD_LABELS.values())
    rows = ui.nodes(labels)
    for task in tasks:
        card = next((row for row in rows if row.get('id') == 'work-card-' + task['id']), None)
        index = labels.index(BOARD_LABELS[task['state']])
        headings = [row for row in rows if row['matches'][index]]
        if card is None:
            return False
        x = card.get('x')
        positions = [row['x'] for row in headings if 'x' in row]
        if x is not None and positions:
            matches = any(abs(x - position) < 55 for position in positions)
        else:
            # A flattened parent has several headings, so shared ancestry does not identify the column.
            parent = card.get('parent')
            siblings = [row for row in rows if row.get('parent') == parent
                        and any(row['matches'])]
            matches = parent is not None and len(siblings) == 1 and siblings[0] in headings
        if not matches:
            return False
    return True


def check_work_run_versions(ui, history):
    # Check the individual run's label as well as its text. Other rows can
    # contain the same v-number, so a global text match alone is insufficient.
    for index, run in enumerate(history):
        identifier = f"work-run-version-{run['id']}"
        if index and history[index - 1]['bot_version'] != run['bot_version']:
            wait_for(lambda: ui.element(identifier) and ui.contains(f"v{run['bot_version']}", exact=True),
                     '版本变化后详情显示版本号')
        else:
            require(not ui.element(identifier), '两次执行版本相同时详情不显示版本号')


def prepare_work_version_fixture(service, crew):
    # The failed worker remains at v1; its replacement gets v2 before dispatch.
    replacement = crew['change']
    definition = {key: value for key, value in replacement.items() if key not in ('id', 'version')}
    status, updated = service.request('PUT', f"/v1/bots/{replacement['id']}", definition,
                                      {'If-Match': f"\"{replacement['version']}\""})
    require(status == 200 and updated['id'] == replacement['id']
            and updated['version'] == replacement['version'] + 1, '准备版本变化的执行者夹具')
    crew['change'] = updated


def m2_work(ui, bot):
    service = ui.service
    ui.ready(bot)
    crew = service.seed_crew(bot)
    prepare_work_version_fixture(service, crew)

    def tasks():
        matches = {task['title']: task for task in service.get('/v1/tasks')['items'] if task['title'] in TITLES.values()}
        return [matches[title] for title in TITLES.values()] if len(matches) == len(TITLES) else None

    def runs(task):
        return service.get(f"/v1/tasks/{task['id']}/runs")['items']

    def reviews(task):
        return service.get(f"/v1/tasks/{task['id']}/reviews")['items']

    def ensure_board():
        if not ui.contains('看板', exact=True):
            ui.press('work-view-toggle')

    def show_board(expected, label):
        ui.press('work-section')
        ensure_board()
        wait_for(lambda: board_state(ui, expected), label, 18)

    def open_card(task):
        ensure_board()
        identifier = f"work-card-{task['id']}"
        wait_for(lambda: ui.element(identifier), '看板有 HTTP 对应的卡片', 18)
        ui.press(identifier)

    def open_content(identifier, ref, marker):
        ui.press(identifier)
        expected = ui.content(ref)
        require(marker in expected, 'HTTP 内容缺少对应夹具标记')
        ui.wait_text(marker, label='弹层显示 HTTP 内容标记')
        ui.press('work-content-verification')
        ui.wait_text(ref['sha256'][:12], label='弹层详细显示相同内容哈希')
        ui.press('work-content-close')

    try:
        ui.send('UI派活')
        changed, checked = wait_for(tasks, '主管经 CLI 派两件活')
        require(changed['change'] and not checked['change'] and all(t['owner_bot'] == bot['id'] for t in (changed, checked)),
                'Task 的改动类型和主管身份')
        active = wait_for(lambda: (current if (current := tasks()) and all(
            t['state'] == 'running' and any(r['status'] == 'running' for r in runs(t)) for t in current) else None),
            '两件活各有运行中的 fake 执行', 20)
        show_board(active, 'HTTP 与看板的两张进行中卡片')
    finally:
        (service.root / 'release').touch()

    def settled():
        histories = [runs(task) for task in (changed, checked)]
        if len(histories[0]) == 2 and len(histories[1]) == 1 and all(
                rs[-1]['status'] == 'done' for rs in histories):
            return histories
        return None

    change_runs, check_runs = wait_for(settled, '两件活完成执行，改动活换人一次', 25)
    require([(r['executor'], r['status']) for r in change_runs] ==
            [(crew['quota']['id'], 'failed'), (crew['change']['id'], 'done')]
            and check_runs[0]['executor'] == crew['read']['id'], '额度故障后的换人、只查活执行人')
    require(change_runs[0]['bot_version'] != change_runs[1]['bot_version'], '夹具的两次执行版本不同')
    require((service.workspace / 'change' / ARTIFACT).read_text().strip() == HANDOFFS[True]
            and not (service.workspace / 'read' / ARTIFACT).exists(), '改动执行留下产物，只查执行未写该产物')

    service.stage_handoff(change_runs[-1])
    ui.ready(bot)
    ui.send('UI整理交回')
    changed, checked = wait_for(lambda: (current if (current := tasks())
                                         and [t['state'] for t in current] == ['waiting', 'waiting'] else None),
                                '两件活均待验收')
    require(not reviews(changed) and not reviews(checked), '待验收期间两件活均无验收记录')
    show_board((changed, checked), '两件待验收的活均归入等待列')

    for task, run, executor, marker in ((changed, change_runs[-1], crew['change'], HANDOFFS[True]),
                                        (checked, check_runs[-1], crew['read'], HANDOFFS[False])):
        handoffs = [row['message']['body_ref'] for row in ui.messages(run['session_id'])
                    if row.get('turn_id') == run['id'] and row['message']['kind'] == 'handoff']
        require(len(handoffs) == 1, '每件活只产生一笔可追溯的交回')
        wait_for(lambda: ui.element(f"work-task-{task['id']}"), '活列表有 HTTP 对应的活')
        open_card(task)
        ui.wait_text(executor['name'], label='详情显示 HTTP 对应的执行者')
        ui.wait_text(run['model'], label='详情显示 HTTP 对应的模型')
        ui.wait_text(EFFORT_LABELS[run['effort']], label='详情显示 HTTP 对应的思考程度')
        check_work_run_versions(ui, runs(task))
        ui.wait_text('已结束', label='详情显示已结束的执行')
        ui.wait_text('还没有验收记录', label='详情显示还没有验收记录')
        if task['change']:
            ui.wait_text(crew['quota']['name'], label='详情保留额度耗尽的执行者')
            ui.wait_text('额度用尽', label='详情显示上次执行错误')
        ref = handoffs[0]
        open_content(f"work-handoff-{run['id']}-{ref['sha256']}", ref, marker)
        if task['change']:
            require(task['evidence'] == [ref], 'HTTP 证据指向该交回')
            open_content(f"work-evidence-{ref['sha256']}", ref, marker)

    # The person concludes the hand-backs in the window. 「要求返工」 needs a reason, 「通过」 does
    # not; both are confirmed before they are sent, and both are recorded as the owner's own verdict.
    def owner_reviews(task):
        return service.get(f"/v1/tasks/{task['id']}/owner-reviews")

    def owner_verdict(task, verdict, reason):
        open_card(task)
        wait_for(lambda: ui.element(f"work-accept-{task['id']}"), '待验收的活详情有「通过」入口', 18)
        wait_for(lambda: ui.element(f"work-rework-{task['id']}"), '待验收的活详情有「要求返工」入口', 18)
        ui.press(f"work-rework-{task['id']}" if verdict == 'rework' else f"work-accept-{task['id']}")
        if verdict == 'rework':
            ui.set('work-rework-reason', reason)
        ui.press('work-owner-review-confirm')
        record = wait_for(lambda: next((r for r in owner_reviews(task)['items'] if r['verdict'] == verdict), None),
                          'HTTP 记下本人的验收结论')
        require(record['reviewer'] == 'owner' and record['reason'] == reason
                and record['revision'] == task['revision'], '本人验收记录的内容与界面输入一致')
        wait_for(lambda: ui.element(f"work-accept-{task['id']}") is None
                 and ui.element(f"work-rework-{task['id']}") is None, '结论提交后两个按钮都消失', 15)
        ui.wait_text('你本人', label='详情显示本人验收记录')
        ui.wait_text('要返工' if verdict == 'rework' else '通过', label='详情显示本人验收结论')
        return record

    # 取消不留痕迹：开「要求返工」、写理由、再取消，服务端仍在等本人验收。
    open_card(changed)
    ui.press(f"work-rework-{changed['id']}")
    ui.set('work-rework-reason', '先不提交')
    ui.press('work-owner-review-cancel')
    require(owner_reviews(changed)['items'] == [] and owner_reviews(changed)['awaiting'],
            '取消后没有本人验收记录，服务端仍在等本人验收')

    owner_verdict(changed, 'rework', '交回缺一份核对记录')
    owner_verdict(checked, 'accept', '')
    require(all(not owner_reviews(task)['awaiting'] for task in (changed, checked)), '两件活都不再等本人验收')

    # The board has a read-only review history. Use the fake independent reviewer
    # from its conversation to exercise that history, without claiming board writes.
    reviewer = crew['reviewer']
    for verdict, label, shown in (('rework', '返工', '要返工'), ('pass', '通过', '通过')):
        ui.ready(reviewer)
        ui.send('UI验收' + label)
        targets = (changed, checked) if verdict == 'pass' else (changed,)
        records = []
        for task in targets:
            review = wait_for(lambda: next((r for r in reviews(task) if r['verdict'] == verdict), None),
                              'HTTP 独立验收记录')
            require(review['reviewer_bot'] == reviewer['id'] and review['revision'] == task['revision']
                    and review['reviewer_bot'] != task['owner_bot']
                    and all(r['executor'] != reviewer['id'] for r in runs(task))
                    and review['run_watermark'] > 0, '独立验收者、活版本与 Run 水位')
            records.append((task, review))
        changed, checked = tasks()
        require(all(t['state'] == 'waiting' for t in (changed, checked)), '验收后、收尾前两件活仍在等待')
        show_board((changed, checked), '返工或尚未收尾均留在等待列')
        for task, review in records:
            open_card(task)
            ui.wait_text(reviewer['name'], label='详情显示 HTTP 对应的验收者')
            ui.wait_text(shown, label='详情显示 HTTP 对应的验收结论')
            open_content(f"work-review-{review['id']}-notes", review['notes_ref'], NOTES[verdict])

    ui.ready(bot)
    ui.send('UI收尾')
    finished = wait_for(lambda: (current if (current := tasks()) and all(t['state'] == 'done' for t in current) else None),
                        '独立验收通过后主管收尾')
    show_board(finished, '两张完成卡片与 HTTP 一致')
    return ('部分：已从窗口派两类活，核对看板、额度换人、交回、证据、本人要求返工与本人通过、'
            '独立验收的返工与两件活的通过记录。返工为验收记录，同一交回未重做。unknown、App 重开及真模型未覆盖。')
