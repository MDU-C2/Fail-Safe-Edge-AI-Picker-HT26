#include "object_depth.hpp"
#include "depth_calibration.hpp"
#include "placement_common.hpp"

#include <opencv2/imgproc.hpp>
#include <algorithm>
#include <array>
#include <charconv>
#include <cmath>
#include <cstdint>
#include <limits>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <system_error>

namespace lynx {
namespace {
using json = nlohmann::json;
constexpr int kMaxWidth = 1920, kMaxHeight = 1080;
constexpr std::size_t kMaxDetections = 64, kMaxMaskBytes = 64 * 1024 * 1024;
constexpr std::size_t kMaxObjectCropPixels = 262144, kMaxRetainedCropPixels = 8388608;
constexpr double kCupZMin = -30.0, kCupZMax = 150.0;

[[noreturn]] void invalid(const char* message) { throw std::invalid_argument(message); }

double number(const json& value) {
    if (!value.is_number() || value.is_boolean()) invalid("Expected a finite numeric value");
    const double result = value.get<double>();
    if (!std::isfinite(result)) invalid("Expected a finite numeric value");
    return result;
}

int integer(const json& value, int low, int high) {
    if (!value.is_number_integer() || value.is_boolean()) invalid("Expected bounded integer");
    if (value.is_number_unsigned()) {
        const auto result = value.get<std::uint64_t>();
        if (result > static_cast<std::uint64_t>(high)) invalid("Integer exceeds limit");
        if (result < static_cast<std::uint64_t>(std::max(0, low))) invalid("Integer below limit");
        return static_cast<int>(result);
    }
    const auto result = value.get<std::int64_t>();
    if (result < low || result > high) invalid("Integer outside limits");
    return static_cast<int>(result);
}

// Python round(float, digits) rounds the exact binary value to decimal places.
// nearbyint(value*10) is NOT equivalent (e.g. Python round(1.15,1) is 1.1).
// Fixed to_chars uses nearest decimal rounding without locale or fenv mutation.
double rounded(double value, int digits) {
    if (!std::isfinite(value)) invalid("Coordinate calculation is not finite");
    std::array<char, 512> buffer{};
    const auto formatted = std::to_chars(buffer.data(), buffer.data() + buffer.size(),
                                         value, std::chars_format::fixed, digits);
    if (formatted.ec != std::errc{}) invalid("Coordinate rounding failed");
    double result = 0;
    const auto parsed = std::from_chars(buffer.data(), formatted.ptr, result);
    if (parsed.ec != std::errc{} || parsed.ptr != formatted.ptr || !std::isfinite(result))
        invalid("Coordinate rounding failed");
    return result;
}

json measurement(const std::optional<double>& value) {
    return value ? json(rounded(*value, 1)) : json(nullptr);
}

struct CameraGeometry {
    double fx, fy, cx, cy;
    DepthCalibration depth_calibration;
    cv::Matx33d scaled_rotation;
    cv::Vec3d translation;
    cv::Vec3d robot(double u, double v, double depth) const {
        const cv::Vec3d point((u-cx)*depth/fx, (v-cy)*depth/fy, depth);
        const cv::Vec3d result = scaled_rotation * point + translation;
        for (int i = 0; i < 3; ++i)
            if (!std::isfinite(result[i])) invalid("Robot coordinate is not finite");
        return result;
    }
};

CameraGeometry geometry(const json& config, int width, int height) {
    if (!config.is_object() || !config.contains("intrinsics") || !config.contains("calibration"))
        invalid("Missing camera geometry");
    const auto& intr = config.at("intrinsics");
    const auto& cal = config.at("calibration");
    CameraGeometry result{};
    result.depth_calibration = DepthCalibration::from_json(cal);
    result.fx = number(intr.at("fx")); result.fy = number(intr.at("fy"));
    result.cx = number(intr.at("cx")); result.cy = number(intr.at("cy"));
    if (result.fx <= 0 || result.fy <= 0) invalid("Focal lengths must be positive");
    if (intr.contains("width") && integer(intr.at("width"), 1, kMaxWidth) != width)
        invalid("Intrinsics width disagrees with frame");
    if (intr.contains("height") && integer(intr.at("height"), 1, kMaxHeight) != height)
        invalid("Intrinsics height disagrees with frame");
    const double scale = number(cal.at("scale"));
    if (scale <= 0) invalid("Calibration scale must be positive");
    const auto& rotation = cal.at("R"); const auto& translation = cal.at("t");
    if (!rotation.is_array() || rotation.size() != 3 || !translation.is_array() || translation.size() != 3)
        invalid("Invalid calibration dimensions");
    for (int row = 0; row < 3; ++row) {
        if (!rotation[row].is_array() || rotation[row].size() != 3) invalid("Invalid rotation dimensions");
        result.translation[row] = number(translation[row]);
        for (int col = 0; col < 3; ++col) {
            result.scaled_rotation(row, col) = scale * number(rotation[row][col]);
            if (!std::isfinite(result.scaled_rotation(row, col))) invalid("Invalid scaled rotation");
        }
    }
    if (cal.contains("tag_offset")) {
        const auto& offset = cal.at("tag_offset");
        if (!offset.is_array() || offset.size() != 3) invalid("Invalid tag offset");
        for (const auto& part : offset) (void)number(part);
    }
    return result;  // The planner, not Detector.describe, applies the tag offset.
}

std::optional<double> median(std::vector<std::uint16_t>& samples) {
    if (samples.empty()) return std::nullopt;
    const auto middle = samples.begin() + static_cast<std::ptrdiff_t>(samples.size()/2);
    std::nth_element(samples.begin(), middle, samples.end());
    const double upper = *middle;
    if (samples.size()%2) return upper;
    return (upper + *std::max_element(samples.begin(), middle))/2.0;
}

using PixelIndices = std::vector<std::uint32_t>;

std::optional<double> values_at(const cv::Mat& depth, const cv::Rect& bounds, const PixelIndices& points,
                                std::size_t* valid_count = nullptr) {
    std::vector<std::uint16_t> values;
    values.reserve(points.size());
    for (const auto index : points) {
        const auto value = depth.at<std::uint16_t>(bounds.y+index/bounds.width, bounds.x+index%bounds.width);
        if (value) values.push_back(value);
    }
    if (valid_count) *valid_count = values.size();
    return median(values);
}

struct MaskGeometry {
    cv::Rect bounds;
    cv::Mat crop;
    // Crop-local uint32 indices avoid two full-image cv::Point vectors when a
    // large mask is returned. Each index is bounded by 1920*1080.
    PixelIndices pixels, core;
    double u = 0, v = 0;
};

MaskGeometry mask_geometry(const cv::Mat& raw, int origin_x, int origin_y) {
    MaskGeometry result;
    const auto local = cv::boundingRect(raw);
    if (local.empty()) invalid("Native mask is empty");
    result.bounds = cv::Rect(origin_x+local.x, origin_y+local.y, local.width, local.height);
    result.crop = raw(local);  // View of immutable caller payload; never retained in output.
    result.pixels.reserve(static_cast<std::size_t>(cv::countNonZero(result.crop)));
    std::uint64_t sx = 0, sy = 0;
    for (int y = 0; y < result.crop.rows; ++y) {
        const auto* row = result.crop.ptr<unsigned char>(y);
        for (int x = 0; x < result.crop.cols; ++x) if (row[x]) {
            const cv::Point point(x+result.bounds.x, y+result.bounds.y);
            result.pixels.push_back(static_cast<std::uint32_t>(y*result.crop.cols+x));
            sx += point.x; sy += point.y;
        }
    }
    result.u = static_cast<double>(sx)/result.pixels.size();
    result.v = static_cast<double>(sy)/result.pixels.size();
    // Match picker_depth.mask_depth: central half of the tight mask bounds,
    // rounded up and intersected with the original mask. An empty core stays
    // empty; edges must never become substitute depth evidence.
    const int core_width = (result.bounds.width+1)/2;
    const int core_height = (result.bounds.height+1)/2;
    const int left = (result.bounds.width-core_width)/2;
    const int top = (result.bounds.height-core_height)/2;
    result.core.reserve(result.pixels.size());
    for (const auto index : result.pixels) {
        const int x = index%result.bounds.width;
        const int y = index/result.bounds.width;
        if (x >= left && x < left+core_width && y >= top && y < top+core_height)
            result.core.push_back(index);
    }
    return result;
}

std::string base64(const std::vector<unsigned char>& bytes) {
    constexpr char alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string result;
    result.reserve((bytes.size()+2)/3*4);
    for (std::size_t i = 0; i < bytes.size(); i += 3) {
        const std::uint32_t value = (std::uint32_t(bytes[i]) << 16) |
            (i+1 < bytes.size() ? std::uint32_t(bytes[i+1]) << 8 : 0) |
            (i+2 < bytes.size() ? std::uint32_t(bytes[i+2]) : 0);
        result += alphabet[(value >> 18)&63]; result += alphabet[(value >> 12)&63];
        result += i+1 < bytes.size() ? alphabet[(value >> 6)&63] : '=';
        result += i+2 < bytes.size() ? alphabet[value&63] : '=';
    }
    return result;
}

json segmentation(const MaskGeometry& mask) {
    const std::size_t count = static_cast<std::size_t>(mask.crop.rows)*mask.crop.cols;
    std::vector<unsigned char> packed((count+7)/8, 0);
    std::size_t index = 0;
    for (int y = 0; y < mask.crop.rows; ++y)
        for (int x = 0; x < mask.crop.cols; ++x, ++index)
            if (mask.crop.at<unsigned char>(y, x)) packed[index/8] |= static_cast<unsigned char>(1u << (7-index%8));
    return {{"encoding", "base64-packbits-big"}, {"origin", {mask.bounds.x, mask.bounds.y}},
            {"size", {mask.bounds.height, mask.bounds.width}}, {"data", base64(packed)}};
}

cv::Mat unpack_mask(const json& encoded, int width, int height, int& x, int& y) {
    if (!encoded.is_object() || !encoded.contains("size")) invalid("Invalid retained segmentation");
    const auto& size = encoded.at("size");
    if (!size.is_array() || size.size() != 2) invalid("Invalid retained mask geometry");
    const int rows = integer(size[0], 1, height), cols = integer(size[1], 1, width);
    if (static_cast<std::size_t>(rows)*cols > kMaxObjectCropPixels)
        invalid("Retained object mask exceeds resource limit");
    // Share the strict packbits decoder with placement. Check the smaller
    // object crop bound before it allocates an image-sized decoded mask.
    const auto region = placement::decode_mask(encoded, cv::Size(width, height));
    if (!region.valid()) invalid("Invalid retained mask encoding or geometry");
    x = region.x; y = region.y;
    return region.mask;
}

json describe(const std::string& name, double confidence, const MaskGeometry& mask,
              const std::vector<cv::Mat>& depths, const CameraGeometry& camera,
              const json& previous_frames = json::array(), const json& previous_robot_frames = json::array()) {
    auto calibrated_median = [&](const cv::Mat& depth) -> std::optional<double> {
        const auto raw = values_at(depth, mask.bounds, mask.core);
        const double value = raw ? camera.depth_calibration.correct(*raw) : 0.;
        return value > 0. ? std::optional<double>(value) : std::nullopt;
    };
    auto value = calibrated_median(depths.back());
    json frames = previous_frames, robot_frames = previous_robot_frames;
    if (depths.size() > 1 || !previous_frames.empty()) {
        double sum = 0;
        std::size_t count = 0;
        for (const auto& current : previous_frames) if (!current.is_null()) {
            sum += number(current);
            ++count;
        }
        for (const auto& depth : depths) {
            const auto current = calibrated_median(depth);
            frames.push_back(measurement(current));
            if (current) {
                // V4 averages the logged per-frame mask medians.
                sum += rounded(*current, 1);
                ++count;
                robot_frames.push_back(rounded(camera.robot(mask.u, mask.v, *current)[2], 1));
            } else {
                robot_frames.push_back(nullptr);
            }
        }
        if (count) value = sum/count;
    }
    json result = {{"class", name}, {"confidence", rounded(confidence, 3)},
        {"x_px", rounded(mask.u, 1)}, {"y_px", rounded(mask.v, 1)},
        {"x_mm", nullptr}, {"y_mm", nullptr}, {"z_mm", measurement(value)},
        {"robot_x_mm", nullptr}, {"robot_y_mm", nullptr}, {"robot_z_mm", nullptr},
        {"mask_area_px", mask.pixels.size()}, {"segmentation", segmentation(mask)}, {"diameter_mm", nullptr}};
    if (value) {
        result["x_mm"] = rounded((mask.u-camera.cx)*(*value)/camera.fx, 1);
        result["y_mm"] = rounded((mask.v-camera.cy)*(*value)/camera.fy, 1);
        const auto robot = camera.robot(mask.u, mask.v, *value);
        result["robot_x_mm"] = rounded(robot[0], 1); result["robot_y_mm"] = rounded(robot[1], 1);
        result["robot_z_mm"] = rounded(robot[2], 1);
        result["diameter_mm"] = rounded(2*std::sqrt(mask.pixels.size()/std::acos(-1.0))*(*value)/camera.fx, 1);
    }
    if (depths.size() > 1 || !previous_frames.empty()) { result["z_frames_mm"] = frames; result["robot_z_frames_mm"] = robot_frames; }
    return result;
}

void mark_bases(json& objects, const std::vector<std::array<double, 4>>& boxes) {
    for (std::size_t i = 0; i < objects.size(); ++i) {
        auto& object = objects[i];
        if (object.at("class") != "CUP BASE") continue;
        const double u = object.at("x_px").get<double>(), v = object.at("y_px").get<double>();
        const auto& base = boxes[i]; const double mx = (base[2]-base[0])/2, my = (base[3]-base[1])/2;
        bool in_cup = false, near_handle = false;
        for (std::size_t j = 0; j < objects.size(); ++j) {
            const auto& box = boxes[j];
            if (objects[j].at("class") == "CUP")
                in_cup |= box[0] <= u && u <= box[2] && box[1] <= v && v <= box[3];
            if (objects[j].at("class") == "CUP HANDLE")
                near_handle |= box[0] <= base[2]+mx && box[2] >= base[0]-mx &&
                               box[1] <= base[3]+my && box[3] >= base[1]-my;
        }
        const auto& z = object.at("robot_z_mm");
        const bool cup_height = !z.is_null() && z.get<double>() >= kCupZMin && z.get<double>() <= kCupZMax;
        object["in_cup"] = in_cup; object["near_handle"] = near_handle;
        object["cup_height"] = cup_height; object["is_cup"] = in_cup || near_handle || cup_height;
    }
}
}  // namespace

nlohmann::json describe_objects(const nlohmann::json& detections,
                               const std::vector<unsigned char>& masks,
                               const std::vector<cv::Mat>& depths,
                               const nlohmann::json& config) {
    if (!detections.is_object()) invalid("Invalid detection document");
    const int width = integer(detections.at("width"), 1, kMaxWidth);
    const int height = integer(detections.at("height"), 1, kMaxHeight);
    if (depths.empty() || depths.size() > 9) invalid("Expected one to nine depth frames");
    for (const auto& depth : depths)
        if (depth.type() != CV_16UC1 || depth.cols != width || depth.rows != height)
            invalid("Depth samples must be aligned CV_16UC1 frames");
    const auto camera = geometry(config, width, height);
    const auto& names = config.at("names");
    if (!names.is_array() || names.size() < 3 || names.size() > 4) invalid("Invalid class names");
    std::set<std::string> unique_names;
    for (const auto& name : names) {
        if (!name.is_string() || name.get_ref<const std::string&>().empty()) invalid("Invalid class name");
        unique_names.insert(name.get<std::string>());
    }
    if (unique_names.size() != names.size() || !unique_names.count("CUP") ||
        !unique_names.count("CUP BASE") || !unique_names.count("CUP HANDLE")) invalid("Missing or duplicate cup classes");
    const auto& items = detections.at("detections");
    if (!items.is_array() || items.size() > kMaxDetections || masks.size() > kMaxMaskBytes)
        invalid("Detection payload exceeds limit");
    json objects = json::array();
    std::vector<std::array<double, 4>> boxes;
    std::size_t offset = 0, retained_crop_pixels = 0;
    for (std::size_t index = 0; index < items.size(); ++index) {
        const auto& item = items[index];
        const int class_id = integer(item.at("class_id"), 0, static_cast<int>(names.size())-1);
        const double score = number(item.at("score"));
        if (score < 0 || score > 1) invalid("Invalid detection confidence");
        const auto& raw_box = item.at("box_xyxy"); const auto& roi = item.at("mask_bbox");
        if (!raw_box.is_array() || raw_box.size() != 4 || !roi.is_array() || roi.size() != 4)
            invalid("Invalid detection geometry");
        std::array<double, 4> box{};
        for (int i = 0; i < 4; ++i) box[i] = number(raw_box[i]);
        if (!(box[0] >= 0 && box[1] >= 0 && box[0] < box[2] && box[1] < box[3] && box[2] <= width && box[3] <= height))
            invalid("Detection box exceeds frame");
        const int x = integer(roi[0], 0, width-1), y = integer(roi[1], 0, height-1);
        const int w = integer(roi[2], 1, width-x), h = integer(roi[3], 1, height-y);
        if (!(x >= std::ceil(box[0]) && y >= std::ceil(box[1]) && x+w <= std::ceil(box[2]) && y+h <= std::ceil(box[3])))
            invalid("Mask rectangle exceeds detection box");
        const auto size = static_cast<std::size_t>(w)*h;
        if (integer(item.at("mask_offset"), 0, static_cast<int>(kMaxMaskBytes)) != static_cast<int>(offset) ||
            integer(item.at("mask_length"), 1, static_cast<int>(kMaxMaskBytes)) != static_cast<int>(size) ||
            offset > masks.size() || size > masks.size()-offset) invalid("Invalid mask payload offsets");
        for (std::size_t i = offset; i < offset+size; ++i) if (masks[i] > 1) invalid("Mask values must be binary");
        const cv::Mat raw(h, w, CV_8U, const_cast<unsigned char*>(masks.data()+offset));
        offset += size;
        const std::string name = names[class_id].get<std::string>();
        if (name != "CUP" && name != "CUP BASE" && name != "CUP HANDLE") continue;
        // Bound crop-local distance maps, coordinate vectors and encoded masks
        // before mask_geometry allocates them, including sparse oversized ROIs.
        if (size > kMaxObjectCropPixels || size > kMaxRetainedCropPixels-retained_crop_pixels)
            invalid("Retained object masks exceed perception resource limits");
        retained_crop_pixels += size;
        // Detector.analyse skips empty masks without renumbering detections.
        if (!cv::countNonZero(raw)) continue;
        const auto mask = mask_geometry(raw, x, y);
        auto object = describe(name, score, mask, depths, camera);
        object["detection_id"] = index;
        object["bbox_xyxy"] = {rounded(box[0], 1), rounded(box[1], 1), rounded(box[2], 1), rounded(box[3], 1)};
        objects.push_back(std::move(object)); boxes.push_back(box);
    }
    if (offset != masks.size()) invalid("Unclaimed mask bytes");
    mark_bases(objects, boxes);
    return objects;
}

nlohmann::json extend_object_depths(const nlohmann::json& previous,
                                   const std::vector<cv::Mat>& depths,
                                   const nlohmann::json& config) {
    const int width = integer(config.at("intrinsics").at("width"), 1, kMaxWidth);
    const int height = integer(config.at("intrinsics").at("height"), 1, kMaxHeight);
    if (depths.size() != 2 || !previous.is_array() || previous.size() > kMaxDetections)
        invalid("Adaptive depth requires two extra frames and bounded previous objects");
    for (const auto& depth : depths)
        if (depth.type() != CV_16UC1 || depth.cols != width || depth.rows != height)
            invalid("Extra depth frames must match the original observation");
    const auto camera = geometry(config, width, height);
    json result = json::array();
    std::set<int> identities;
    std::size_t total_pixels = 0;
    for (const auto& object : previous) {
        const int id = integer(object.at("detection_id"), 0, static_cast<int>(kMaxDetections)-1);
        if (!identities.insert(id).second) invalid("Duplicate retained detection identity");
        const auto name = object.at("class").get<std::string>();
        if (name != "CUP" && name != "CUP BASE" && name != "CUP HANDLE") invalid("Invalid retained class");
        const double confidence = number(object.at("confidence"));
        if (confidence < 0 || confidence > 1) invalid("Invalid retained confidence");
        const auto& frames = object.at("z_frames_mm");
        const auto& robot_frames = object.at("robot_z_frames_mm");
        if (!frames.is_array() || frames.size() != 3 || !robot_frames.is_array() || robot_frames.size() != 3)
            invalid("Adaptive continuation requires exactly three initial depth medians");
        for (std::size_t i = 0; i < frames.size(); ++i) {
            if (frames[i].is_null() != robot_frames[i].is_null()) invalid("Inconsistent retained depth evidence");
            if (!frames[i].is_null()) {
                if (number(frames[i]) <= 0) invalid("Invalid retained optical depth");
                (void)number(robot_frames[i]);
            }
        }
        int x = 0, y = 0;
        const auto raw = unpack_mask(object.at("segmentation"), width, height, x, y);
        if (raw.total() > kMaxRetainedCropPixels-total_pixels) invalid("Retained masks exceed resource limits");
        total_pixels += raw.total();
        const auto mask = mask_geometry(raw, x, y);
        auto updated = describe(name, confidence, mask, depths, camera, frames, robot_frames);
        updated["detection_id"] = id;
        updated["bbox_xyxy"] = object.at("bbox_xyxy");
        if (name == "CUP BASE") {
            // These two relations depend only on the unchanged RGB boxes.
            if (!object.at("in_cup").is_boolean() || !object.at("near_handle").is_boolean())
                invalid("Invalid retained base relations");
            updated["in_cup"] = object["in_cup"]; updated["near_handle"] = object["near_handle"];
            const auto& z = updated["robot_z_mm"];
            const bool cup_height = !z.is_null() && z.get<double>() >= kCupZMin && z.get<double>() <= kCupZMax;
            updated["cup_height"] = cup_height;
            updated["is_cup"] = object["in_cup"].get<bool>() || object["near_handle"].get<bool>() || cup_height;
        }
        result.push_back(std::move(updated));
    }
    return result;
}

}  // namespace lynx
