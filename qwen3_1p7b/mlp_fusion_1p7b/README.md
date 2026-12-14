# Qwen3-1.7B 整层 W4A8 MLP 融合核

目标为 KV260 的 xck26-sfvc784-2LV-c，Vitis HLS 2026.1，周期 6.667 ns。Vitis C 仿真已通过，T=1..8 共 73,728 个 FP32 输出逐位匹配，零行、未用行与全部 5 种状态码均通过。使用确定性合成权重，未用真实模型权重。C 综合已通过，所有流水循环达到 II=1。未运行 RTL 协同仿真、布局布线或板测。

## 导出说明

artifacts 中为 HLS 原始打包文件和 SHA-256。C 综合成功。Vivado 在 package_xo 已写出文件并生成 IP ZIP 后退出异常，外层 export_design 报 IMPL 213-28。另用 Vivado 独立执行 package_xo，命令返回后打印 Completed package_xo，随后退出也报 0xc0000008。两次调用栈均涉及 libXil_lmgr11.dll 和 xv_commonxillic.dll。尚未验证 Vitis 链接或板端运行。

保留两次打包日志与交叉验证结果。两包 CRC 通过，194 项 IP 引用全部存在且内容逐字节一致，component.xml 仅创建时间不同，核元数据一致。原始 kernel.xml 与旧核 SHA-256 完全一致。二次打包仅用于核查。核验通过不代表导出进程正常退出。

## 本机复现

本次使用 C 盘短路径，D 盘保留为脚本默认。确保当前进程的 XILINXD_LICENSE_FILE 指向本机有效许可。本次选用 D 盘 2026.1 目录中的 Xilinx (1).lic。以下示例使用新的构建目录。

```powershell
$root = 'C:/Windows/Temp/kv17_rebuild'
./run_local.ps1 -Step csim -BuildRoot "$root/sim"
# 仅当 Vitis 成功编译 csim.exe 而 MSYS tee 失败时，直接执行同一仿真程序
./run_csim_direct.ps1 -BuildRoot "$root/sim"
./run_local.ps1 -Step synth -SyncClang -BuildRoot "$root/syn"
python archive.py "$root/syn" "$root/sim"
```

本次 Vitis 2026.1 使用 Clang 16 和 csim.mk 生成 csim.exe，MSYS 的 cat 和 tee 在受限环境中无法创建命名对象。直接执行该程序并记录标准输出，退出码 0。reports/csim.log 为直接运行日志，reports/csim_wrapper.log 为原始启动日志。归档脚本在传入第二个目录时读取 csim_direct.log。正常环境下也可以将 csim 和 synth 放在同一新目录中，直接运行两步，再将目录作为唯一参数传给 archive.py。

常规 v++ 在 Clang reflow 结束时三次遇到 Tcl 线程无效句柄。-SyncClang 用 vitis-run 执行 build_sync.tcl，只对本次 Tcl 会话中的 Clang reflow 命令同步等待并读取输出，保留原始参数、退出错误和诊断，随后用 export_design 导出 XO。工具安装未改动。修改时钟或器件时请同步更新 cfg 和 Tcl。

需要独立复核时，在综合完成且已生成 IP ZIP 后运行 `./package.ps1 -BuildRoot "$root/syn"`，再运行 `python verify_xo.py "$root/syn" repacked.xo`。遇到非零退出码必须检查日志。

默认生成确定性合法 W4 和 FP32 scale，独立标量参考按字节解码，逐位比较 T=1..8 共 73,728 个输出。第八行全零，未用行检查哨兵。状态码依次为成功 0、输入 scale 无效 1、SwiGLU 非有限 2、down scale 无效 3、token 数无效 4。异常测试用单位点积与 2^-72 输入 scale 令乘积为 2^-145，除以 127 后下溢到 0，严格检查状态码 3。该用例依赖 C 仿真保留次正规数。仅状态 0 可读取结果。

可用 `-CsimMode rtl` 做 T=1,2 的短 C 仿真。真实权重可先用以下命令拼接再仿真。完整 28 层用 `--layers all`。输入命名为 l00_gate.w.bin、l00_gate.sw.bin，up 和 down 同理。

```powershell
python pack_fused_weights.py --input-dir D:/sidecar --output-dir D:/temp/kv260_mlp_1p7b_v1/layer0_fused --layers 0
./run_local.ps1 -Step csim -FusedDir D:/temp/kv260_mlp_1p7b_v1/layer0_fused
```

## 实现与验收

8 个 token 共用每拍解码的 32 个 W4。首个位置直接初始化 INT32 点积，后续位置逐项累加。restore 直接读取块尾的 scale，按组顺序执行两次 FP32 乘法和一次加法。无效 token 不读取激活，不参与恢复与写回。gate 与乘积共用双端口 URAM。SwiGLU 用清除符号位的 IEEE 754 位模式比较有限绝对值，异常标记在循环结束后统一检查。量化保留半值取偶。

| HLS 指标 | 旧 4B | 新 1.7B | 验收 |
|---|---:|---:|---|
| 目标周期 | 6.667 ns | 6.667 ns | 150 MHz |
| 预计周期 | 6.104 ns | 6.104 ns | <6.67 ns，未达 5.5 ns 争取值 |
| BRAM_18K | 97 | 110 / 288，38.2% | <70% |
| URAM | 15 | 12 / 64，18.8% | <50% |
| DSP | 52 | 332 / 1248，26.6% | <50% |
| LUT | 16,880 | 35,334 / 117,120，30.2% | <65% |
| FF | 10,711 | 26,069 / 234,240，11.1% | <50% |
| SwiGLU | 无流水，38 拍/次 | II=1，67 拍/32 项 | ≤2 |
| 量化 | 无流水，32 拍/次 | II=1，6,177 拍/行 | ≤2 |
| compute_tile | DATAFLOW，8,109–97,293 拍 | DATAFLOW，5,901–12,013 拍 | 组数固定时无 T 串行循环 |
| consume_groups 每组 | 229–1,559 拍 | 191 拍 | ≤220 拍 |

每个 token 的后处理模块约 192 × 67 + 6,177 = 19,041 拍，未计外层控制。加载每组 171 拍，消费每组 191 拍。MAC 和恢复的流水循环分别迭代 128 和 32 次，计入流水填充后模块分别为 133 和 53 拍。旧核 T=8 每组 1,559 拍，新核 191 拍，按同一组工作量估算约 8.16 倍。该比值只适用于组内消费阶段。

旧值来自 4B 的顶层和 consume_groups 综合报告。新核最小和最大 tile 周期分别对应 16 组与 48 组，无法用二者的比值衡量 T=1 与 T=8 的差距。输入、写回和后处理仍随 T 变化。顶层最坏 7,583,120 拍将不同投影的最大循环范围叠加，不能用作实际单层延迟。预计最高频率为 163.83 MHz，MAC 模块有 8,192 高扇出信号，后续需检查实际布线时序，尚无 200 MHz 或端到端加速结论。

## 主机接口契约

顶层 w4a8_mlp，ap_ctrl_hs，SP_W4A8_128x32_V1。指针均为 64 位。输入与输出按行排列。

| 参数 | 偏移 | 内容 |
|---|---|---|
| weights | 0x10 | 1,179,648 个 128 位字 |
| weight_scales | 0x1C | 294,912 个 FP32 |
| input | 0x28 | T × 2048 INT8 |
| input_scales | 0x34 | T 个 FP32 |
| token_count | 0x40 | uint32，1 至 8 |
| output | 0x48 | T × 2048 FP32 |
| status | 0x54 | 1 个 uint32 |

| 投影 | 权重字节偏移 | scale 字节偏移 | scale 元素偏移 |
|---|---:|---:|---:|
| gate | 0 | 0 | 0 |
| up | 6,291,456 | 393,216 | 98,304 |
| down | 12,582,912 | 786,432 | 196,608 |
| 结束 | 18,874,368 | 1,179,648 | 294,912 |
