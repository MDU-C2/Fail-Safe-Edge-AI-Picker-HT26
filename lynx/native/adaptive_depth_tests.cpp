// Offline geometry parity; no model, camera, network or robot calls.
#include "object_depth.hpp"
#include <iostream>
#include <stdexcept>

using json = nlohmann::json;

void check(bool value, const char* message) {
    if (!value) throw std::runtime_error(message);
}

template<class Fn> void rejects(Fn action) {
    try { action(); } catch (const std::exception&) { return; }
    throw std::runtime_error("Invalid adaptive input was accepted");
}

int main() {
    try {
        const json config = {{"intrinsics", {{"width", 12}, {"height", 10},
            {"fx", 100.}, {"fy", 110.}, {"cx", 6.}, {"cy", 5.}}},
            {"calibration", {{"scale", 1.}, {"R", {{1.,0.,0.},{0.,1.,0.},{0.,0.,-1.}}},
                {"t", {500.,100.,700.}}, {"tag_offset", {-115.,0.,40.}},
                {"depth_scale", .9626350781434575}, {"depth_offset", 3.2}}},
            {"names", {"CUP", "CUP BASE", "CUP HANDLE", "TRAY"}}};
        // Asymmetric pixels ensure reprojection uses the exact mask centroid.
        const std::vector<unsigned char> mask = {1,1,1,1, 1,1,1,0, 1,1,0,0, 1,0,0,0};
        const json detections = {{"width", 12}, {"height", 10}, {"detections", json::array({
            {{"class_id", 1}, {"score", .93442}, {"box_xyxy", {1.8,1.8,8.1,8.1}},
             {"mask_bbox", {2,2,4,4}}, {"mask_offset", 0}, {"mask_length", 16}}
        })}};
        for (const auto& values : {std::vector<int>{500,510,520,530,540},
                                  std::vector<int>{0,500,0,530,0},
                                  std::vector<int>{0,0,0,0,0},
                                  std::vector<int>{500,500,500,650,650}}) {
            std::vector<cv::Mat> all;
            for (int value : values) all.emplace_back(10,12,CV_16UC1,cv::Scalar(value));
            const auto first = lynx::describe_objects(detections, mask, {all[0],all[1],all[2]}, config);
            const auto extended = lynx::extend_object_depths(first, {all[3],all[4]}, config);
            const auto expected = lynx::describe_objects(detections, mask, all, config);
            check(extended == expected, "Three-plus-two must equal a single five-frame geometry evaluation");
            check(extended[0]["segmentation"] == first[0]["segmentation"], "Mask identity changed");
            auto invalid = first;
            invalid[0]["z_frames_mm"] = {500,500};
            rejects([&] { lynx::extend_object_depths(invalid, {all[3],all[4]}, config); });
            invalid = first;
            invalid[0]["segmentation"]["data"] = "!!!!";
            rejects([&] { lynx::extend_object_depths(invalid, {all[3],all[4]}, config); });
            invalid = first;
            invalid.push_back(first[0]);
            rejects([&] { lynx::extend_object_depths(invalid, {all[3],all[4]}, config); });
            rejects([&] { lynx::extend_object_depths(first, {all[3]}, config); });
        }
        std::cout << "Adaptive depth geometry parity and malformed-input checks passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
