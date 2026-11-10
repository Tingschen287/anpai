# 本机证明桥

`HumanProofBridge` 只监听运行目录内的 `human-proof.sock`，目录权限 0700、socket 权限 0600。`MacSignedPeer` 从内核取得连接者 audit token，检查有效用户，并用 macOS Security.framework 验证运行中代码的签名要求。非 macOS、签名不符或验证失败均拒绝。签名 App 必须在用户确认选项之后才发送 `issue`；桥不接受调用方自报身份。`issue_resume` 尚未实现。

服务集成时，可信启动代码必须：

1. 给 `ProofAuthority(store, owner_principal, load_key(runtime_dir))` 传本机 bearer 对应的已验证 owner principal。启动代码须经 `Store.register_principal(..., 'human', 'mac_signed')` 和 `Store.register_owner(...)` 建立该身份；不能从 HTTP 请求取得 principal。`runtime_dir` 在服务重启间保持一致。
2. 生产构造 `MacSignedPeer(bundle_id, team_id=team_id)`，其中 bundle ID 和 Team ID 是随受信 App 打包的固定配置。使用该验证器启动 `HumanProofBridge(runtime_dir, authority, verifier)`，退出时关闭。不能从网络请求或不可信插件配置签名要求。
3. 后端 context 提供 `store`、`local_principal`、`proof_authority` 和 `authenticate_session(token)`。后者须查询服务签发的会话注册信息，返回 `{principal, role: 'owner', session_id, bot_id}`；无效、过期或外部会话返回 `None`。HTTP 服务先验证 bearer，不能让 HTTP 客户端直接调用 handler 或签发证明。
4. 连接器调用 `delivery_for_session(context, decision_id, session_id)` 读取持久答复。当前只记录唯一的待投递结果，没有唤醒、投递确认或自动重派；连接器接入后仍需完成 05 的真实链路。

开发构建在隔离测试账号的私有目录生成临时测试证书和私钥，不提交私钥。准备以下 `openssl.cnf`，以私有目录路径设置 `ANPAI_DEV_DIR`：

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

带 action 的决定在缺少 `record_decision_gate(store, decision, kind)` 事务钩子时拒绝答复。钩子只能通过 store 写入批准或拒绝的闸门记录，不得在事务中执行外部动作；当前 store 没有该写入接口，不能把测试替身当作已实现闸门。所有外部动作仍须保持关闭。

测试中的可注入验证器只是替身，不应注入生产服务。真实签名 App、用户确认、另一系统用户和主管收到答案仍需集成验收；同一 OS 用户也不是恶意进程隔离边界。

决定正文和选项在进入这些 handler 前还须经过服务统一的秘密过滤器；本分支没有实现该共享过滤器，接通前不能将未过滤输入用于生产。
