# KV260 Qwen3-4B 线性核运行时

本目录把第 364 步 GGUF 的 gate、up、down 接到 sp_linear_v1 主机接口。按模型实例保存路由。选中的投影以驻留权重句柄调用线性核，其余投影沿用 GGUF 运算。归一化、SwiGLU、残差和注意力仍由原模型图计算。

## 构建

从项目根目录在 WSL 执行。LLAMA_SOURCE 指向已锁定的 81e39ad34368329b5db77620721510fd91107e80 源码，CANDIDATE_SOURCE 指向一个新的源码目录，BUILD_DIR 为该候选的构建目录。

~~~bash
python3 runtime/qwen3_4b/prepare_graph_source.py "$LLAMA_SOURCE" "$CANDIDATE_SOURCE"
cmake -S "$CANDIDATE_SOURCE" -B "$BUILD_DIR" -G Ninja \
    -DCMAKE_TOOLCHAIN_FILE="$PWD/platform/linux/aarch64-ubuntu2204.cmake" \
    -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF \
    -DGGML_CPU_ARM_ARCH=armv8-a -DGGML_BACKEND_DL=OFF -DLLAMA_BUILD_TESTS=OFF \
    -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF
cmake --build "$BUILD_DIR" --target llama-server -j8
~~~

## 准备候选配置

开发机上预备 ARM64 主机库、其板级后端配置及关联文件、已验收的 B 侧 sidecar、投影清单。投影清单是 JSON 数组。例如第 0 层联调使用 [[0,"gate"],[0,"up"],[0,"down"]]。最终层清单以实板和质量决策为准。

~~~bash
python runtime/qwen3_4b/prepare_deployment.py \
    "$HOST_LIBRARY" "$BACKEND_CONFIG" "$SIDECAR_MANIFEST" "$SELECTED_PROJECTIONS" \
    "$BUNDLE/deployment.json" --timeout-ms 30000 --trace-batches
~~~

工具在开发机核对全量交付的 108 个投影及其 216 个载荷文件。第 0 层联调另支持标为 `A_LAYER0_BOARD_FIXTURE` 的清单，仅含同源 gate、up、down 三组权重和 scale，固定选择这三个投影。工具核对所选清单的全部文件，并将模型、主机库、后端配置、sidecar 清单的 SHA-256 写入配置。迁移到板上时保留这些文件与配置的相对位置。后端配置中的平台数据、xclbin、内存窗口和预算来自对应版本的实板核验。

## 第 0 层数值验收

使用 B 交付的独立参考输出，为 gate、up、down 各准备 T=1、T=8 两份样本。每份 JSON 写明 n、k、t 和五个二进制文件 w、sw、xq、sx、expected_y 的相对路径及 SHA-256。expected_y 为行优先的小端 FP32。开发机安装 NumPy，先运行以下命令，把六份样本的权重与部署清单逐字节配对，并独立重算全部 161,280 个输出。

~~~bash
python3 modules/linear_A/qwen3_4b/check_layer0.py "$BUNDLE/deployment.json" \
    --gate "$REF/gate-t1.json" "$REF/gate-t8.json" \
    --up "$REF/up-t1.json" "$REF/up-t8.json" \
    --down "$REF/down-t1.json" "$REF/down-t8.json" > "$RUN/layer0-pc.json"
~~~

取得独占板卡窗口并核对 xclbin 后，将 check_layer0.py、check_projection.py 放在板端同一目录。使用相同部署和样本运行上述命令，增加 --board，将结果保存为 layer0-board.json。三个权重句柄在同一个 XRT 上下文中驻留，六次调用分别记录任务编号、输入输出散列、主机核对的完成数及原始状态报告。使用本次上电的 boot ID 和部署摘要归档板测记录。

## 启动与计数

在板卡租约和已验证的硬件配置生效后，由本次候选的服务进程使用以下环境变量。MODEL 指向锁定的 Q4_K_M GGUF，SERVER 指向新构建的 ARM64 程序。同一程序未设置 QWEN3_4B_DEPLOYMENT 时走原生 CPU 路径。

~~~bash
SERVER="$SERVER" MODEL="$MODEL" MODEL_PORT="$MODEL_PORT" sh "$BUNDLE/start-production.sh"
~~~

正式部署将 start-production.sh 与默认生成的 deployment.json 放在同一目录，保持 trace_batches=false。启动脚本直接执行推理服务。微批跟踪、逐调用诊断及内存采样仅在单独的验收入口启用。

服务在加载模型时检查实际 GGUF、主机库和配置哈希，打开后端后核对硬件执行类型、build ID 和 xclbin 身份，再逐个验载荷并上传选定权重。单个投影按最多 8 行分批，全部成功后才向模型图提交输出。任一批失败会保留错误码并中止该模型实例的后续计算。硬件状态不明时保留上下文，按板卡恢复流程确认 DMA 已停止后再释放。

GGUF 校验完成后、打开 XRT 前，服务按所选投影的真实文件偏移，对张量内部整页执行 Linux 映射与文件缓存回收提示。边界页继续供相邻张量使用。启动日志记录提示的字节数。实板用 bench/qwen3_4b/gguf_residency.py 采集每个投影的实际驻留页数，并同时记录 CMA 和 BO 读数，以评估联合内存占用。

开启 --trace-batches 后，服务日志中的 KV260_LINEAR_BATCH 记录本微批的输入行数、末层输出行数、主机累计提交数、成功返回的分批数和已交给计算图的完整投影数。同一实例内相邻记录的差值用于核对工作量。计数由主机采集，硬件 meta 和下游消费的独立证据随板测归档。

第 0 层实板诊断可在独立的板测入口设置 `QWEN3_4B_TRACE_JOBS=1`。使用刚启动的单工作进程，保留从权重装入开始的标准错误日志。每个选中投影记录权重句柄及载荷 SHA-256。每次成功调用记录从 BO 读回的 40 字节核元数据和 FP32 输出摘要，整个投影写入模型图后再从图节点逐批读取字节并计算摘要。诊断模式同时启用微批日志。正式计时使用默认关闭的逐任务诊断配置。

下面的命令按独立预期的微批表逐项核对。例如 17 个输入 token 按 12、5 行执行、只取末 token 输出，再解码 1 行时，微批表为 `[[12,0],[5,1],[1,1]]`。采集时另存板卡启动 ID、平台与 xclbin 身份、请求及响应，保证各项证据对应同一实板运行。

~~~bash
python bench/qwen3_4b/verify_job_receipts.py "$BUNDLE/deployment.json" "$EXPECTED_SCHEDULE" "$WORKER_LOG"
~~~

核元数据中的计数每次从零开始，成功时为一。核对器报告能与模型图字节对应的任务数，全局硬件计数保持 null。

### 线性核完成等待

4B 主机库默认在两次 XRT 状态检查之间等待 50 微秒。每次等待以本次任务的截止时间为上限。
