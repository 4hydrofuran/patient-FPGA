# KV260 同板配对测速

在独占板卡的测试窗口中先校验模型。固定请求由 prepare_pairs.py 生成，性能集包括两个病例的 12 条请求，追问沿用冻结的对话历史。每次 replay_one.py 从发送本地模型请求开始计时，到流的结束标记到达为止。网页回看、病例质量和核返回数据分别随相应实测记录归档。

~~~bash
python3 worker_observation.py "$GGUF" "$RUN/model-pin.json"
python3 paired_timing.py "$FIXTURE" > "$RUN/order.csv"
python3 replay_one.py "$FIXTURE" "$INDEX" "$PORT" "$RUN/$RECEIPT" \
    --worker-pid "$SERVER_PID" --model-pin "$RUN/model-pin.json"
python3 paired_timing.py "$FIXTURE" --results "$RUN" --worker-policy "$RUN/policy.json"
~~~

每行 order.csv 指定本次应运行的服务、请求序号和回执文件名。在该服务就绪后重放。正式对照使用同一套上下文、线程、微批和缓存设置。policy.json 的 machine_sha256 来自独立的板卡身份记录，fixture_sha256 来自冻结请求，cpu_executable_sha256 和 candidate_executable_sha256 来自各自构建清单，candidate_deployment_sha256 使用本次实测的部署配置。两种服务可以来自同一个可执行文件，候选进程还必须装入配置锁定的主机库。计算程序哈希和监听套接字归属的两次核对位于请求计时区间之外。

每轮报告首字、预填充、解码与整句时间或速度、实际输入输出 token 数，以及模型 RSS 和系统内存的采样峰值。采样间隔为 2 秒，并在请求前后各取一个样本。系统已占用内存按 MemTotal 减 MemFree 计算，含文件缓存；系统不可用内存估计按 MemTotal 减 MemAvailable 计算。CMA 取采样的最低余量，最长采样间隔随结果保存。

每批的原始加速比是逐题 CPU 耗时除以候选耗时后的中位数。为判断收益能否与已观察到的波动区分，先用每题两次 CPU 校准的较慢耗时除以较快耗时，再用该题原始加速比除以这一波动比。两批的原始和调整后中位数均高于 1 才记录为超出已观测波动。这个判断适用于这批固定病例。两批均更快但改善仍落在波动范围内时，再做独立的完整复测并保留各次结果。最终交付还要核对候选的真实硬件执行和完整病例质量。
# 病例质量回放

质量集使用板端 CPU 基线的 14 个原始 requests.json，共 72 轮。每组都包含完整的同题追问。首问清空历史，追问引用本次候选对上一轮的实际回答。性能集的固定历史继续用于配对测速。

在开发机上用本次选定的部署配置生成策略。INPUT_INDEX 为已核对的 frozen-inputs.json，LOCK 为该批病例的 quality-lock.json。BOARD 为实板清点记录，RELEASE 为 ARM64 服务和主机库的构建清单。部署配置启用 trace_batches。

~~~bash
python3 prepare_quality_policy.py "$INPUT_INDEX" "$LOCK" "$BOARD" "$RELEASE" "$DEPLOYMENT" "$POLICY"
~~~

在已取得板卡租约的窗口，每批使用一个新启动的独占候选服务，线程、上下文、缓存和采样设置与 CPU 基线相同。stderr 直接写入本批独立日志。使用 worker_observation.py 为本次板上 GGUF 建立一次 model-pin.json。下例以 batch-01 为例，最后一项输出目录须为新路径。

~~~bash
python3 quality_batch.py "$FIXTURES/batch-01/requests.json" "$POLICY" "$MODEL_PIN" "$LOG" "$RUN/batch-01" \
    --pid "$SERVER_PID" --port "$PORT" --deployment "$DEPLOYMENT"
~~~

服务正常关闭后，把该批完整 stderr 日志保存为 batch-01/server.log。其余 13 批沿用相同策略、部署和 GGUF。采集器将每个回复与前文、逐批模型提交计数和日志区间重新对应后，输出供逐项评审的文件。

~~~bash
python3 collect_candidate_quality.py "$FIXTURES" "$RUN" "$LOCK" "$POLICY" "$DEPLOYMENT" "$RUN/review-input.jsonl"
~~~

断网冷启动压测时可在板上独立运行 stability_sample.py，将温度、CPU 频率、风扇 PWM、OOM 计数及余量按启动 ID 和单调时钟保存。duration-s 填写能覆盖该次连续问诊的秒数，在验收时与实际会话起止时间核对。

~~~bash
python3 stability_sample.py --duration-s "$SECONDS_TO_RECORD" --interval-s 5 --output "$RUN/thermal.jsonl"
~~~

## 断网冷启动四场问诊

在正式供电操作前记录当前 boot ID。将已校验的模型、候选部署、网页、题卡和测试工具放到板上。通过串口保存关机与冷启动记录，拔下管理网线后，在新启动的板端使用独占租约，启动只监听回环地址的候选模型服务和网页。模型服务启用批次计数，stderr 写入该次启动的新文件。重新校验模型并建立本次板上的 model-pin.json。

~~~bash
python3 offline_sessions.py "$POLICY" "$FIXTURES/requests.json" "$DEPLOYMENT" "$MODEL_PIN" \
    "$WEB/manifest.json" "$WEB_RELEASE" "$MODEL_LOG" "$RUN/offline-sessions" \
    --pid "$SERVER_PID" --gateway-pid "$GATEWAY_PID" --model-port "$MODEL_PORT" --web-port "$WEB_PORT" \
    --previous-boot "$PREVIOUS_BOOT"
~~~

WEB_RELEASE 为打包后核对过的网页发布记录，含 manifest_sha256。该检查通过网页的开场、提问、结束和回看接口连续运行两例共四场十二轮，核对实际模型返回、图计算计数、零缓存和磁盘回看的文本。冷启动与实际拔线由串口和现场记录补证。脚本同步记录温度、OOM 计数和网口状态，结果随模型日志保存。网页保留 D11 对既往问答的摘要，质量集回放则使用完整对话角色序列，两套结果各自归档。

若从冷启动直接运行整套验收，先在板上将两个已核对归档分别解到 RUNTIME 和 WEB，并让部署配置指向 RUNTIME 内的主机库。使用同一组已冻结的质量策略、请求集和模型。在 A 协调器持有并验证本次板卡租约期间，以应用账户运行下列命令。外层租约覆盖模型校验、十二轮生成和服务退出。板端日志写入新目录，租约标识由外层传递。

~~~bash
python3 run_offline.py "$RUNTIME" "$WEB" "$RUNTIME_RELEASE" "$WEB_RELEASE" \
    "$POLICY" "$FIXTURES/requests.json" "$DEPLOYMENT" "$MODEL" "$RUN" \
    --previous-boot "$PREVIOUS_BOOT" --model-port "$MODEL_PORT" --web-port "$WEB_PORT"
~~~

入口匹配模型和网页发布记录，逐文件校验安装内容，在实际断网的板上启动回环服务，保存进程号、模型与网页日志、十二轮问答、各轮图计数及会话回看。结束时先关闭网页，再检查唯一模型槽已空闲，等待模型正常退出。协调器依据本次服务退出记录及板卡状态释放租约。若 services.json 标记 REQUIRES_COORDINATOR_REVIEW，保留现有租约，由 A 按记录的进程和 XRT 状态执行恢复。

在开发机执行 `python3 package_offline.py offline.pyz` 可将运行入口及其 Python 模块打包为一个文件。板端用 `python3 -I offline.pyz` 替换上述命令中的 `python3 run_offline.py`，参数相同，只需 Python 标准库。
