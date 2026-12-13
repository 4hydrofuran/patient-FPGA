# KV260 4B 线性核链接

在现有 WSL 协作构建队列中加载锁定的 Vitis 2026.1 环境。INPUTS 指向 qwen3-4b-link-inputs.json，CLOCK_INPUTS 指向从同一份 XSA 和 XO 提取的 200mhz-input-check.json。每次使用队列工作区下的新子目录。以下命令以仓库根目录为起点。

~~~bash
python3 platform/qwen3_4b/linear/link_candidate.py \
    "$INPUTS" "$CLOCK_INPUTS" "$JOB_DIR/link-150" --target-mhz 150
~~~

传入 --inputs-only 可在链接前核对工具版本、平台、XO 和配置的 SHA-256。150 MHz 使用平台默认时钟。进行 200 MHz 增强实验时，将目标改为 200 并使用另一个新目录，配置通过时钟 ID 4 把计算单元的 ap_clk 接到 clk_out5。

成功链接后，工具比对 xclbin 的 BITSTREAM 段与本次实现的 bit 文件，并核对容器中的 XO 路径和工具版本。Vivado 从本次布线后的 DCP 生成报告。link-result.json 保存 CU 实际连接的时钟、设计整体与该时钟域的建立与保持裕量、脉宽、布线状态、CU 和整机资源用量，以及报告和产物摘要。失败时保留已生成的日志和退出信息。

进入实板阶段前，结合本次 DRC、CDC、methodology 报告复核告警，核对 xclbin 元数据、内存组和平台启动配套。随后用板上运行记录独立确认核构建号、数值与稳定性。

链接成功时，container 目录留存从本次 xclbin 取出的 IP_LAYOUT、CONNECTIVITY、MEM_TOPOLOGY、GROUP_CONNECTIVITY、GROUP_TOPOLOGY 和 EMBEDDED_METADATA，以及同次生成的 HWH。检查逐项比较 XO 与容器的 17 个寄存器参数，核对单 CU 的控制范围、高电平有效的中断接线、五个 AXI 主接口和六个指针的物理内存及 XRT group。实板 BO 分配预算来自本次加载后实际可用的低地址区间及读回试验。

## 150 MHz 板端固件

在开发机用本次生成的 HWH、板上启动时的基准 DTB 和既有 irq2 设备树工具准备覆盖层。命令会离线合并两棵树，核对 CU 寄存器、时钟、中断控制器、ZOCL 的 32 路中断，以及合并前后的内存节点和启动参数。

~~~bash
python3 platform/qwen3_4b/linear/prepare_overlay.py "$HWH" "$BOOT_BASE_DTB" "$OVERLAY"
~~~

取得本次实现的时序、布线、容器记录后，使用同一套 Vitis 2026.1 的 bootgen 和 xclbinutil 生成固件包。

~~~bash
python3 platform/qwen3_4b/linear/package_firmware.py "$LINK_RESULT" "$XCLBIN" "$ROUTED_BIT" \
    "$HWH" "$OVERLAY" "$OUT"
~~~

输出位于 OUT/package。firmware/qwen3-4b-150 内含固件、覆盖层与单槽 shell 描述，runtime 内保留与该固件配对的 xclbin。工具将 xclbin 内的 BITSTREAM 与布线产物逐字节摘要核对，再核对 bootgen 输出的每个 32 位配置字。板上加载、卸载与原配置恢复在下一次独占板卡窗口验收。
