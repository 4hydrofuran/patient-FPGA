// Exercise the loader used by the original linear CU with the concatenated files.
#include "deployment.cpp"
#include <iostream>

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    using namespace qwen3_4b;
    const auto manifest = read_json(argv[1]);
    const fs::path root = argv[2];
    size_t checked = 0;
    for (const auto &entry : manifest.at("entries")) {
        const int layer = entry.at("layer");
        const std::string op = entry.at("op");
        const size_t part = op == "gate" ? 0 : op == "up" ? 1 : 2;
        const auto prefix = std::string("layer") + (layer < 10 ? "0" : "") +
                            std::to_string(layer) + "_mlp_fused.";
        const auto &files = entry.at("files");
        payload<uint8_t>(root, files.at("w.bin"), 9830400, "uint8_packed_signed4", prefix+"w.bin", part);
        payload<float>(root, files.at("sw.bin"), 614400, "float32_le", prefix+"sw.bin", part);
        ++checked;
    }
    const auto &gate = manifest.at("entries").at(0).at("files").at("w.bin");
    try {
        payload<uint8_t>(root, gate, 9830400, "uint8_packed_signed4", "layer00_mlp_fused.w.bin", 1);
    } catch (const std::runtime_error &e) {
        if (std::string(e.what()).find("payload integrity failed") == std::string::npos) throw;
        std::cout << "Verified projection pairs: " << checked << ". Wrong offset rejected.\n";
        return checked == 108 ? 0 : 1;
    }
    return 1;
}
