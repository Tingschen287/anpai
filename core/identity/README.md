# 本机证明桥

`HumanProofBridge` 只监听运行目录内的 `human-proof.sock`，目录权限 0700、socket 权限 0600。`MacSignedPeer` 从内核取得连接者 audit token，检查有效用户，并用 macOS Security.framework 验证运行中代码的签名要求。非 macOS、签名不符或验证失败均拒绝。签名 App 必须在用户确认选项之后才发送 `issue`，续接前发送 `issue_resume`；桥不接受调用方自报身份。

`issue_resume` 绑定 principal、旧会话 id、当前 lease_id 和 generation；只对 unknown/ended、有 native id 且租约仍有效的会话签发。签发、重试、60 秒时效和单次消费规则与答复证明相同，两种证明不能互换。续接 handler 在账本事务内调 `consume_resume`，新会话与证明消费一起提交。

`SessionIdentities` 为建立或续接的每个会话签发一个 `ANPAI_SESSION`，映射到 `{principal: "session:<id>", role, session_id, bot_id}`；role 取 bot 的 trust。持久模式使用私有分片，重启时保留；账本与分片共同决定凭证是否有效。旧文件迁移未完成或完成标记未持久化时不回收身份。

## 迁移停在待迁移时怎么办

每次启动会有一条「会话身份待迁移」告警，写明原因、坏记录数（可能未知）和路径。服务照常启动。
在数据目录的 `run/` 下，原文件叫 `session-identities.json`，备份同名加 `.bak`。迁移先校验整份原文件，再改名为备份；改名后只从备份重放。两份都在时，内容必须逐字节相同。
先停服务，将两份文件留存在仅本人可读的地方。在本机用 `cmp -s` 核对两份内容，用 `python3.12 -m json.tool 文件路径 >/dev/null 2>&1` 检查 JSON 语法，别把内容贴出去。
确认哪份是最后一份可信旧文件后，把另一份移出 `run/`，保留可信文件的 `0600` 权限后重启。磁盘故障修好后可直接重启重试。保留已有分片和完成标记，别为重试清空它们。
当前完成标记为 `session-identities.json.d/migration-complete-v2`；旧名 `migration-complete` 不再读取，无需移走。当前标记异常时，只有确认迁移从未完成，才能停服务移走异常标记后重试。
实在无法恢复时，停服务，把原文件、`.bak` 和 `session-identities.json.d/` 一起移出 `run/` 再启动。移走的分片中的凭据也会失效，对应会话要重新续接才拿到新身份。

### 已知局限

- 磁盘写失败导致分片未落盘时，原本有效的旧身份会被拒绝，直到重试成功。
- 启动恢复期间 `anpai status` 仍报成功，业务路由报未实现，恢复只占启动的一小段。
- 清理临时分片时，如果同一用户在程序检查后故意把自己的私有目录换成链接，清理仍可能受到影响。
- 迁移期间整份 JSON 占用内存，上轮评审 1 万条约 2.7 MiB，本轮用约 1.6 MiB 的 1 万条合成 JSON 测得峰值约 10.1 MiB（Python tracemalloc，跳过分片写入）。

独立评审在热缓存下实测，含账本查询的身份校验由约 10.4 微秒增至 136.2 微秒/次。不增加身份缓存，以免撤销后缓存失效遗漏。

`python3.12 -m core.api` 已按下列要求接好：登记 owner、构造 ProofAuthority、按签名配置起桥（不配时拒绝所有对端），后端提供 `local_principal`、`proof_authority`、`authenticate_session` 和 `record_decision_gate`。

服务集成时，可信启动代码必须：

1. 给 `ProofAuthority(store, owner_principal, load_key(runtime_dir))` 传本机 bearer 对应的已验证 owner principal。启动代码须经 `Store.register_principal(..., 'human', 'mac_signed')` 和 `Store.register_owner(...)` 建立该身份；不能从 HTTP 请求取得 principal。`runtime_dir` 在服务重启间保持一致。
2. 生产构造 `MacSignedPeer(bundle_id, team_id=team_id)`，其中 bundle ID 和 Team ID 是随受信 App 打包的固定配置。使用该验证器启动 `HumanProofBridge(runtime_dir, authority, verifier)`，退出时关闭。不能从网络请求或不可信插件配置签名要求。
3. 后端 context 提供 `store`、`local_principal`、`proof_authority` 和 `authenticate_session(token)`。后者须查询服务签发的会话注册信息，返回 `{principal, role: 'owner', session_id, bot_id}`；无效、过期或外部会话返回 `None`。HTTP 服务先验证 bearer，不能让 HTTP 客户端直接调用 handler 或签发证明。
4. 连接器调用 `delivery_for_session(context, decision_id, session_id)` 读取持久答复。当前只记录唯一的待投递结果，没有唤醒、投递确认或自动重派；连接器接入后仍需完成 05 的真实链路。

ad-hoc 开发包没有 Team ID。包内 `service-launch.py` 先验签，读取签名标识和 cdhash，
确认 Info.plist 的 Bundle ID 一致，再通过已有 `--signer-test-anchor adhoc:<cdhash>`
参数启动服务。桥要求同一有效系统用户、相同 Bundle ID 和 cdhash；此模式只用于开发，
同一用户并非恶意进程隔离边界。正式签名使用 `--signer-team-id` 和 Apple 签名锚。
启动入口清除继承的签名身份环境变量，验签或识别失败时拒绝启动。

也可在隔离测试账号的私有目录生成临时测试证书和私钥，不提交私钥。准备以下 `openssl.cnf`，以私有目录路径设置 `ANPAI_DEV_DIR`：

```ini
[req]
distinguished_name=dn
x509_extensions=extensions
prompt=no
[dn]
CN=Anpai-Development-Only
[extensions]
basicConstraints=critical,CA:true
keyUsage=critical,digitalSignature,keyCertSign
extendedKeyUsage=codeSigning
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid:always
```

```sh
umask 077
openssl req -new -x509 -newkey rsa:2048 -nodes -days 30 \
  -keyout "$ANPAI_DEV_DIR/test-signing.key" -out "$ANPAI_DEV_DIR/test-signing.crt" \
  -config "$ANPAI_DEV_DIR/openssl.cnf"
openssl x509 -in "$ANPAI_DEV_DIR/test-signing.crt" -noout -fingerprint -sha1
```

开发配置将该证书指纹去掉冒号后传给 `test_anchor_sha1`，并传 App bundle ID；自签名证书的本机信任、钥匙串及 App 签名由开发环境配置。仓库不修改系统信任。生产必须用 Apple 认可的团队签名和 Team ID，不能使用测试证书或测试私钥。

证明是随机安装密钥与内核对端身份、随机 request ID 派生的不可预测句柄。运行目录中 `human-proof.key` 是独立生成的 0600 密钥，不能与测试签名私钥混用。store 的幂等账本只存证明摘要、绑定、时效和消费回执；消费、决定答复、事件及唯一待投递结果在同一 store 事务内完成。相同 HTTP 幂等请求重试先返回原结果。证明最多有效 60 秒；网页 Origin 和 bot 会话均不能答复。

带 action 的决定在缺少 `record_decision_gate(store, decision, kind)` 事务钩子时拒绝答复。后端的钩子是 `core/backend/gate.py`：经 store 的 `create_action_invocation`、`record_gate_check` 记下首判（decision）与绑定签名答复的复判。M1 没有登记任何动作，一律按对外动作处理：批准只得影子草稿（shadowed），拒绝得 denied，从不执行。

测试中的可注入验证器只是替身，不应注入生产服务。真实签名 App、用户确认、另一系统用户和主管收到答案仍需集成验收；同一 OS 用户也不是恶意进程隔离边界。

决定正文和选项在进入这些 handler 前还须经过服务统一的秘密过滤器；本分支没有实现该共享过滤器，接通前不能将未过滤输入用于生产。
