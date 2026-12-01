#include <Arduino.h>
#include <EEPROM.h>
#include <cstring>
#include <cmath>
#include <cstdlib>

#include "hx711.h"

namespace {

// =========================
// HX711 PIN CONFIG
// =========================

constexpr uint32_t HX711_DATA_PIN = PA1;
constexpr uint32_t HX711_CLOCK_PIN = PA0;

// =========================
// UART CONFIG
// =========================

constexpr uint32_t SERIAL_BAUD = 115200U;
constexpr bool DEBUG_LOG = false;
constexpr uint32_t HX711_ERROR_RETRY_MS = 5000U;

// =========================
// CALIBRATION STORAGE
// =========================

constexpr uint32_t CALIBRATION_MAGIC = 0x43414C31UL;
constexpr int CALIBRATION_EEPROM_ADDRESS = 0;
constexpr float MIN_VALID_CALIBRATION_FACTOR = 0.1f;
constexpr float MAX_VALID_CALIBRATION_FACTOR = 1000000.0f;

struct CalibrationData {
    uint32_t magic;
    float calibrationFactor;
    int8_t direction;
    uint8_t reserved[3];
    uint32_t checksum;
};
static_assert(sizeof(CalibrationData) == 16, "Keep the existing Flash record layout");

// =========================
// SCALE CONFIG
// =========================

// Set no higher than the rated load cell / mechanical capacity.
constexpr float MAX_CALIBRATION_WEIGHT_GRAMS = 5000.0f;
constexpr int32_t LOAD_DETECTION_THRESHOLD_COUNTS = 1000;

// Samples used to establish the empty-scale zero offset.
constexpr uint8_t TARE_SAMPLES = 50;

constexpr uint8_t CALIBRATION_SAMPLES = 20;
// Hardware log: empty-scale peak-to-peak range 127..240 counts.
// Leave margin for that measured noise; still reject excursions above 300.
constexpr int32_t CALIBRATION_STABLE_RANGE_COUNTS = 300;
constexpr float MAX_CALIBRATION_MEAN_ERROR_FRACTION = 0.02f;
static_assert(TARE_SAMPLES % 2 == 0 && CALIBRATION_SAMPLES % 2 == 0,
              "Quality checks compare equal sample halves");
constexpr uint32_t CALIBRATION_TIMEOUT_MS = 120000U;
constexpr uint32_t CALIBRATION_SAMPLE_TIMEOUT_MS = 15000U;
constexpr uint32_t TARE_SETTLE_MS = 5000U;
constexpr uint32_t TARE_STABILITY_TIMEOUT_MS = 30000U;
constexpr uint32_t RAW_TEST_INTERVAL_MS = 250U;
constexpr uint32_t RAW_TEST_TIMEOUT_MS = 1000U;
constexpr uint8_t RAW_TEST_WINDOW = 20U;

// Samples averaged for every displayed weight.
constexpr uint8_t MEASURE_SAMPLES = 3;

// Minimum interval between measurement attempts.
constexpr uint32_t SAMPLE_INTERVAL_MS = 250U;

// Values inside this deadband are displayed as exactly zero.
constexpr float ZERO_THRESHOLD_GRAMS = 5.0f;

// State machine thresholds.
constexpr float EMPTY_THRESHOLD_G = 10.0f;
constexpr float LOAD_THRESHOLD_G = 15.0f;
constexpr float STABLE_RANGE_G = 2.5f;
constexpr float STABLE_EXIT_DELTA_G = 5.0f;
constexpr uint8_t STABLE_SAMPLE_COUNT = 4U;
constexpr uint8_t LOAD_DETECT_REQUIRED_SAMPLES = 2U;

// Auto-zero is allowed only after the scale has remained empty for a while.
constexpr uint32_t AUTO_ZERO_DELAY_MS = 3000U;
constexpr float AUTO_ZERO_MAX_WEIGHT_G = 5.0f;

enum class ScaleState {
    EMPTY,
    MOVING,
    STABLE
};

enum class CalibrationState {
    IDLE,
    WAIT_WEIGHT_INPUT,
    TARING,
    WAIT_LOAD,
    MEASURING,
        SAVING,
        COMPLETED,
    ERROR
};

// =========================
// GLOBAL OBJECTS
// =========================

// A 250 ms per-sample timeout also covers an HX711 running at 10 SPS.
HX711 scale(HX711_DATA_PIN, HX711_CLOCK_PIN, 250U);

int32_t zeroOffset = 0;
int8_t direction = 0;
float calibrationFactor = 0.0f;
bool tareComplete = false;
bool calibrationComplete = false;
CalibrationState calibrationState = CalibrationState::IDLE;
float referenceWeight = 0.0f;
int32_t candidateOffset = 0;
int32_t candidateTareRange = 0;
float candidateTareMeanVariance = 0;
float candidateTareDrift = 0;
float candidateFactor = 0;
int8_t candidateDirection = 0;
uint32_t calibrationStateAt = 0;
uint32_t calibrationLastReadyAt = 0;
int64_t calibrationSum = 0;
int32_t calibrationMin = 0, calibrationMax = 0;
uint8_t calibrationSampleCount = 0;
int32_t tareRawWindow[TARE_SAMPLES] = {};
int32_t loadedRawWindow[CALIBRATION_SAMPLES] = {};
uint8_t tareRawIndex = 0;
uint32_t tareLastStatsAt = 0;

bool rawTestActive = false;
bool rawTestBaselineValid = false;
bool rawTestDiscardPending = false;
bool rawTestErrorActive = false;
int32_t rawTestBaseline = 0;
int32_t rawTestSamples[RAW_TEST_WINDOW] = {};
uint8_t rawTestCount = 0, rawTestIndex = 0;
uint32_t rawTestLastSampleAt = 0, rawTestLastReadyAt = 0, rawTestLastErrorAt = 0;

uint32_t lastSampleAt = 0U;

ScaleState scaleState = ScaleState::EMPTY;
bool stateReported = false;
float stableSamples[STABLE_SAMPLE_COUNT] = {};
uint8_t stableSampleCount = 0U;
uint8_t stableSampleIndex = 0U;
float stableWeight = 0.0f;
uint32_t movingStartedAt = 0U;
uint32_t emptyStartedAt = 0U;
uint8_t loadDetectCount = 0U;
bool hx711ErrorActive = false;
uint32_t lastHx711ErrorAt = 0U;

constexpr uint8_t COMMAND_BUFFER_SIZE = 64U;
char commandBuffer[COMMAND_BUFFER_SIZE] = {};
uint8_t commandLength = 0U;
bool commandOverflow = false;

uint32_t calculateChecksum(const CalibrationData& data) {
    // FNV-1a over every stored byte except the checksum field itself.
    const uint8_t* bytes = reinterpret_cast<const uint8_t*>(&data);
    const size_t dataLength = sizeof(CalibrationData) - sizeof(data.checksum);
    uint32_t checksum = 2166136261UL;

    for (size_t i = 0U; i < dataLength; ++i) {
        checksum ^= bytes[i];
        checksum *= 16777619UL;
    }

    return checksum;
}

bool isCalibrationValid(const CalibrationData& data) {
    if (data.magic != CALIBRATION_MAGIC) {
        return false;
    }
    if (data.checksum != calculateChecksum(data)) {
        return false;
    }
    if (!std::isfinite(data.calibrationFactor) ||
        data.calibrationFactor < MIN_VALID_CALIBRATION_FACTOR ||
        data.calibrationFactor > MAX_VALID_CALIBRATION_FACTOR) {
        return false;
    }

    return data.direction == 1 || data.direction == -1;
}

bool loadCalibration() {
    CalibrationData data = {};
    EEPROM.get(CALIBRATION_EEPROM_ADDRESS, data);

    if (!isCalibrationValid(data)) {
        return false;
    }

    calibrationFactor = data.calibrationFactor;
    direction = data.direction;
    return true;
}

// Keep the existing address, record layout and checksum. Flush one full record,
// then read physical Flash through EEPROM.get (not the RAM buffer).
bool writeCalibrationRecord(const CalibrationData& data) {
    eeprom_buffer_fill();
    const uint8_t* bytes = reinterpret_cast<const uint8_t*>(&data);
    for (size_t i = 0; i < sizeof(data); ++i) {
        eeprom_buffered_write_byte(CALIBRATION_EEPROM_ADDRESS + i, bytes[i]);
    }
    eeprom_buffer_flush();
    CalibrationData verification = {};
    EEPROM.get(CALIBRATION_EEPROM_ADDRESS, verification);
    return std::memcmp(&verification, &data, sizeof(data)) == 0;
}

bool saveCalibration(float factor, int8_t polarity) {
    CalibrationData previous = {};
    EEPROM.get(CALIBRATION_EEPROM_ADDRESS, previous);
    CalibrationData data = {};
    data.magic = CALIBRATION_MAGIC;
    data.calibrationFactor = factor;
    data.direction = polarity;
    data.checksum = calculateChecksum(data);
    if (!isCalibrationValid(data)) return false;
    if (writeCalibrationRecord(data)) return true;
    // Best-effort physical rollback; official RAM calibration was never changed.
    if (!writeCalibrationRecord(previous)) {
        Serial1.println("CAL,ERROR,FLASH_ROLLBACK_FAILED");
    }
    return false;
}

bool clearStoredCalibration() {
    const CalibrationData emptyData = {};
    return writeCalibrationRecord(emptyData);
}
const char* stateName(ScaleState state) {
    switch (state) {
        case ScaleState::EMPTY:
            return "EMPTY";
        case ScaleState::MOVING:
            return "MOVING";
        case ScaleState::STABLE:
            return "STABLE";
    }

    return "UNKNOWN";
}

void sendReady() {
    Serial1.println("READY");
}

void sendState(ScaleState state) {
    Serial1.print("STATE,");
    Serial1.println(stateName(state));
}

void sendStableWeight(float weight) {
    Serial1.print("WEIGHT,");
    Serial1.print(weight, 1);
    Serial1.println(",STABLE");
}

void sendError(const char* error) {
    Serial1.print("ERROR,");
    Serial1.println(error);
}

void reportHx711Error() {
    const uint32_t now = millis();
    if (!hx711ErrorActive ||
        static_cast<uint32_t>(now - lastHx711ErrorAt) >=
            HX711_ERROR_RETRY_MS) {
        sendError("HX711");
        lastHx711ErrorAt = now;
    }
    hx711ErrorActive = true;
}

void markHx711Healthy() {
    hx711ErrorActive = false;
}

void resetStableBuffer() {
    stableSampleCount = 0U;
    stableSampleIndex = 0U;

    for (uint8_t i = 0U; i < STABLE_SAMPLE_COUNT; ++i) {
        stableSamples[i] = 0.0f;
    }
}

void setState(ScaleState newState) {
    if (stateReported && newState == scaleState) {
        return;
    }

    scaleState = newState;
    stateReported = true;

    if (newState == ScaleState::EMPTY) {
        resetStableBuffer();
        stableWeight = 0.0f;
        loadDetectCount = 0U;
        emptyStartedAt = millis();
    } else if (newState == ScaleState::MOVING) {
        resetStableBuffer();
        loadDetectCount = 0U;
        movingStartedAt = millis();
    }

    sendState(scaleState);
}

void addWeightSample(float weight) {
    stableSamples[stableSampleIndex] = weight;
    stableSampleIndex =
        static_cast<uint8_t>((stableSampleIndex + 1U) % STABLE_SAMPLE_COUNT);

    if (stableSampleCount < STABLE_SAMPLE_COUNT) {
        ++stableSampleCount;
    }
}

bool isWeightStable() {
    if (stableSampleCount < STABLE_SAMPLE_COUNT) {
        return false;
    }

    float minWeight = stableSamples[0];
    float maxWeight = stableSamples[0];

    for (uint8_t i = 1U; i < STABLE_SAMPLE_COUNT; ++i) {
        if (stableSamples[i] < minWeight) {
            minWeight = stableSamples[i];
        }
        if (stableSamples[i] > maxWeight) {
            maxWeight = stableSamples[i];
        }
    }

    return (maxWeight - minWeight) <= STABLE_RANGE_G;
}

float getAverageStableWeight() {
    if (stableSampleCount == 0U) {
        return 0.0f;
    }

    float sum = 0.0f;
    for (uint8_t i = 0U; i < stableSampleCount; ++i) {
        sum += stableSamples[i];
    }

    return sum / static_cast<float>(stableSampleCount);
}

void updateScaleState(float weight) {
    switch (scaleState) {
        case ScaleState::EMPTY:
            if (weight >= LOAD_THRESHOLD_G) {
                if (loadDetectCount < LOAD_DETECT_REQUIRED_SAMPLES) {
                    ++loadDetectCount;
                }

                if (loadDetectCount >= LOAD_DETECT_REQUIRED_SAMPLES) {
                    setState(ScaleState::MOVING);
                    addWeightSample(weight);
                }
            } else {
                loadDetectCount = 0U;
            }
            break;

        case ScaleState::MOVING:
            if (weight < EMPTY_THRESHOLD_G) {
                setState(ScaleState::EMPTY);
                break;
            }

            addWeightSample(weight);
            if (isWeightStable()) {
                stableWeight = getAverageStableWeight();
                setState(ScaleState::STABLE);

                const uint32_t stableTime =
                    static_cast<uint32_t>(millis() - movingStartedAt);
                if (DEBUG_LOG) {
                    Serial1.print("STABLE TIME: ");
                    Serial1.print(static_cast<unsigned long>(stableTime));
                    Serial1.println(" ms");
                }

                // Emit exactly once for each MOVING -> STABLE transition.
                sendStableWeight(stableWeight);
            }
            break;

        case ScaleState::STABLE: {
            if (weight < EMPTY_THRESHOLD_G) {
                setState(ScaleState::EMPTY);
                break;
            }

            float change = weight - stableWeight;
            if (change < 0.0f) {
                change = -change;
            }

            if (change > STABLE_EXIT_DELTA_G) {
                setState(ScaleState::MOVING);
                addWeightSample(weight);
            }
            break;
        }
    }
}

void updateAutoZero(float weight, int32_t raw) {
    if (scaleState != ScaleState::EMPTY) {
        return;
    }
    if (weight <= -AUTO_ZERO_MAX_WEIGHT_G ||
        weight >= AUTO_ZERO_MAX_WEIGHT_G) {
        return;
    }
    if (static_cast<uint32_t>(millis() - emptyStartedAt) <
        AUTO_ZERO_DELAY_MS) {
        return;
    }

    // 0.5% correction per measurement, calculated in 64 bits to avoid overflow.
    const int64_t filteredZero =
        995LL * static_cast<int64_t>(zeroOffset) +
        5LL * static_cast<int64_t>(raw);
    zeroOffset = static_cast<int32_t>(filteredZero / 1000LL);
}

bool tareScale() {
    tareComplete = false;

    Serial1.println("TARE,START");
    Serial1.println("Keep scale EMPTY during startup tare (starts in 5 seconds).");

    if (DEBUG_LOG) {
        Serial1.println();
        Serial1.println("Keep scale EMPTY.");
        Serial1.println("Waiting for stabilization...");
    }
    delay(5000);

    if (DEBUG_LOG) {
        Serial1.println("Taring...");
    }
    zeroOffset = scale.readAverage(TARE_SAMPLES);

    if (zeroOffset == HX711::READ_ERROR) {
        reportHx711Error();
        Serial1.println("TARE,ERROR,HX711_TIMEOUT");
        Serial1.println("Check HX711 wiring, then use CALIBRATE or restart with scale empty.");
        if (DEBUG_LOG) {
            Serial1.println("TARE ERROR: HX711 not ready.");
            Serial1.println("Check VCC, GND, DT=PA1, SCK=PA0.");
        }
        return false;
    }

    markHx711Healthy();
    tareComplete = true;
    Serial1.println("TARE,OK");
    if (DEBUG_LOG) {
        Serial1.print("Zero offset: ");
        Serial1.println(static_cast<long>(zeroOffset));
        Serial1.println("TARE COMPLETE");
    }
    return true;
}

bool calibrationActive() {
    return calibrationState == CalibrationState::WAIT_WEIGHT_INPUT ||
           calibrationState == CalibrationState::TARING ||
           calibrationState == CalibrationState::WAIT_LOAD ||
           calibrationState == CalibrationState::MEASURING ||
           calibrationState == CalibrationState::SAVING;
}

const char* calibrationStateName() {
    switch (calibrationState) {
        case CalibrationState::IDLE: return "IDLE";
        case CalibrationState::WAIT_WEIGHT_INPUT: return "WAIT_WEIGHT_INPUT";
        case CalibrationState::TARING: return "TARING";
        case CalibrationState::WAIT_LOAD: return "WAIT_LOAD";
        case CalibrationState::MEASURING: return "MEASURING";
        case CalibrationState::SAVING: return "SAVING";
        case CalibrationState::COMPLETED: return "COMPLETED";
        case CalibrationState::ERROR: return "ERROR";
    }
    return "UNKNOWN";
}

void resetMeasurementState() {
    resetStableBuffer();
    stableWeight = 0;
    loadDetectCount = 0;
    stateReported = false;
    scaleState = ScaleState::EMPTY;
    emptyStartedAt = millis();
    lastSampleAt = millis();
    if (calibrationComplete && tareComplete) setState(ScaleState::EMPTY);
    else Serial1.println("CALIBRATION_REQUIRED");
}

void setCalibrationState(CalibrationState state) {
    calibrationState = state;
    calibrationStateAt = millis();
    calibrationLastReadyAt = millis();
    calibrationSampleCount = 0;
    calibrationSum = 0;
    tareRawIndex = 0;
    tareLastStatsAt = calibrationStateAt;
}

void reportTareStats() {
    Serial1.print("CAL,TARE_STATS,SAMPLES="); Serial1.print(calibrationSampleCount);
    Serial1.print(",RAW_MIN="); Serial1.print(static_cast<long>(calibrationMin));
    Serial1.print(",RAW_MAX="); Serial1.print(static_cast<long>(calibrationMax));
    Serial1.print(",RANGE=");
    Serial1.print(static_cast<long>(static_cast<int64_t>(calibrationMax) - calibrationMin));
    Serial1.print(",LIMIT="); Serial1.println(static_cast<long>(CALIBRATION_STABLE_RANGE_COUNTS));
    tareLastStatsAt = millis();
}

struct SampleQuality {
    float meanVariance;
    float halfDrift;
};

// Only called with complete, even-sized windows. Integer moments avoid loss
// of precision when raw has a large DC offset and a small noise component.
SampleQuality sampleQuality(const int32_t* values, uint8_t count, uint8_t oldest) {
    int64_t sum = 0, sumSquares = 0, firstHalf = 0, secondHalf = 0;
    for (uint8_t i = 0; i < count; ++i) {
        const int64_t value = values[(oldest + i) % count];
        sum += value;
        sumSquares += value * value;
        if (i < count / 2) firstHalf += value;
        else secondHalf += value;
    }
    const int64_t n = count;
    // s^2 / n = (n * sum(x^2) - sum(x)^2) / (n^2 * (n-1)).
    const float variance = static_cast<float>(n * sumSquares - sum * sum) /
                           static_cast<float>(n * n * (n - 1));
    return {variance, std::fabs(static_cast<float>(firstHalf - secondHalf) /
                               static_cast<float>(count / 2))};
}

void failCalibration(const char* reason) {
    setCalibrationState(CalibrationState::ERROR);
    Serial1.print("CAL,ERROR,");
    Serial1.println(reason);
    Serial1.println(calibrationComplete ?
        "Calibration failed. Previous calibration remains active in RAM." :
        "Calibration failed. No valid calibration available.");
    Serial1.println("Use CALIBRATE to retry.");
    resetMeasurementState();
}

void startManualCalibration() {
    if (calibrationActive()) {
        Serial1.println("CAL,ERROR,BUSY_USE_CANCEL");
        return;
    }
    referenceWeight = 0;
    setCalibrationState(CalibrationState::WAIT_WEIGHT_INPUT);
    Serial1.println("CAL,START");
    Serial1.println("CAL,WAIT_WEIGHT");
    Serial1.println("Enter calibration weight in grams:");
    Serial1.print("Allowed: greater than 0 and at most ");
    Serial1.print(MAX_CALIBRATION_WEIGHT_GRAMS, 1);
    Serial1.println(" g. Keep within your load cell capacity.");
}

bool parseReferenceWeight(const char* text, float& weight) {
    // Decimal grams only, no signs, exponent, spaces, NaN or trailing data.
    bool digit = false, dot = false;
    for (const char* p = text; *p; ++p) {
        if (*p >= '0' && *p <= '9') digit = true;
        else if (*p == '.' && !dot) dot = true;
        else return false;
    }
    if (!digit) return false;
    char* end = nullptr;
    weight = std::strtof(text, &end);
    return *end == '\0' && std::isfinite(weight) && weight > 0 &&
           weight <= MAX_CALIBRATION_WEIGHT_GRAMS;
}

void startRawTest() {
    if (calibrationActive()) { Serial1.println("RAW,ERROR,CALIBRATION_BUSY_USE_CANCEL"); return; }
    if (rawTestActive) { Serial1.println("RAW,ERROR,ALREADY_ACTIVE"); return; }
    rawTestActive = true;
    rawTestBaseline = zeroOffset; // Snapshot only; never tare, auto-zero or write Flash here.
    rawTestBaselineValid = tareComplete;
    rawTestCount = rawTestIndex = 0;
    rawTestDiscardPending = true;
    rawTestErrorActive = false;
    rawTestLastSampleAt = rawTestLastReadyAt = millis();
    Serial1.println("RAW,START,INTERVAL_MS=250,WINDOW=20,CHANNEL_REQUESTED=A,GAIN_REQUESTED=128");
    Serial1.print("RAW,BASELINE,VALID="); Serial1.print(rawTestBaselineValid ? 1 : 0);
    Serial1.print(",OFFSET=");
    if (rawTestBaselineValid) Serial1.println(static_cast<long>(rawTestBaseline));
    else Serial1.println("NA");
    Serial1.println("Keep empty, then place reference, then remove it. Wait 10 seconds at each step. RAW_STOP exits.");
}

void stopRawTest() {
    if (!rawTestActive) { Serial1.println("RAW,ERROR,NOT_ACTIVE"); return; }
    rawTestActive = false;
    Serial1.println("RAW,STOPPED");
    resetMeasurementState();
}

void reportRawTestError(const char* reason) {
    const uint32_t now = millis();
    if (!rawTestErrorActive || static_cast<uint32_t>(now - rawTestLastErrorAt) >= HX711_ERROR_RETRY_MS) {
        Serial1.print("RAW,ERROR,"); Serial1.println(reason);
        rawTestLastErrorAt = now;
    }
    rawTestErrorActive = true;
    rawTestCount = rawTestIndex = 0;
}

void updateRawTest() {
    const uint32_t now = millis();
    if (!scale.isReady()) {
        if (static_cast<uint32_t>(now - rawTestLastReadyAt) >= RAW_TEST_TIMEOUT_MS)
            reportRawTestError("HX711_TIMEOUT");
        return;
    }
    // Drop any conversion held since normal weighing, then pace real samples.
    if (!rawTestDiscardPending &&
        static_cast<uint32_t>(now - rawTestLastSampleAt) < RAW_TEST_INTERVAL_MS) return;
    const int32_t raw = scale.readRaw();
    rawTestLastSampleAt = now;
    if (raw == HX711::READ_ERROR) { reportRawTestError("HX711_READ_FAILED"); return; }
    rawTestLastReadyAt = millis();
    if (raw <= -8388608L || raw >= 8388607L) { reportRawTestError("HX711_SATURATED"); return; }
    rawTestErrorActive = false;
    if (rawTestDiscardPending) { rawTestDiscardPending = false; return; }
    rawTestSamples[rawTestIndex] = raw;
    rawTestIndex = static_cast<uint8_t>((rawTestIndex + 1U) % RAW_TEST_WINDOW);
    if (rawTestCount < RAW_TEST_WINDOW) ++rawTestCount;
    int32_t minimum = rawTestSamples[0], maximum = rawTestSamples[0];
    int64_t sum = 0, squares = 0;
    for (uint8_t i = 0; i < rawTestCount; ++i) {
        const int64_t sample = rawTestSamples[i];
        if (sample < minimum) minimum = static_cast<int32_t>(sample);
        if (sample > maximum) maximum = static_cast<int32_t>(sample);
        sum += sample;
        squares += sample * sample;
    }
    const int64_t n = rawTestCount;
    const float stddev = n > 1 ? std::sqrt(static_cast<float>(n * squares - sum * sum) /
                                          static_cast<float>(n * (n - 1))) : 0;
    Serial1.print("RAW,DATA,MS="); Serial1.print(static_cast<unsigned long>(now));
    Serial1.print(",RAW="); Serial1.print(static_cast<long>(raw));
    Serial1.print(",DELTA=");
    if (rawTestBaselineValid) Serial1.print(static_cast<long>(static_cast<int64_t>(raw) - rawTestBaseline));
    else Serial1.print("NA");
    Serial1.print(",SAMPLES="); Serial1.print(rawTestCount);
    Serial1.print(",MIN="); Serial1.print(static_cast<long>(minimum));
    Serial1.print(",MAX="); Serial1.print(static_cast<long>(maximum));
    Serial1.print(",RANGE="); Serial1.print(static_cast<long>(static_cast<int64_t>(maximum) - minimum));
    Serial1.print(",MEAN="); Serial1.print(static_cast<float>(sum) / static_cast<float>(n), 2);
    Serial1.print(",STDDEV="); Serial1.println(stddev, 2);
}

void handleCommand(const char* command) {
    if (std::strcmp(command, "HELP") == 0) {
        Serial1.println("Commands: CALIBRATE, CANCEL, STATUS, HELP, CLEAR_CAL, OK (WAIT_LOAD), RAW_TEST, RAW_STOP");
        Serial1.println("CALIBRATE -> grams -> empty scale (5 s) -> place reference -> OK -> auto save.");
        Serial1.println("RAW_TEST: observe raw without changing calibration. RAW_STOP: resume weighing.");
        return;
    }
    if (std::strcmp(command, "STATUS") == 0) {
        Serial1.print("STATUS,SCALE="); Serial1.print(stateName(scaleState));
        Serial1.print(",MODE="); Serial1.print(rawTestActive ? "RAW_TEST" : "NORMAL");
        Serial1.print(",CAL="); Serial1.print(calibrationStateName());
        Serial1.print(",VALID="); Serial1.print(calibrationComplete ? 1 : 0);
        Serial1.print(",TARE_OK="); Serial1.print(tareComplete ? 1 : 0);
        Serial1.print(",WEIGHT_G="); Serial1.print(referenceWeight, 3);
        Serial1.print(",CAL_FACTOR="); Serial1.print(calibrationFactor, 6);
        Serial1.print(",DIRECTION="); Serial1.println(static_cast<int>(direction));
        return;
    }
    if (std::strcmp(command, "RAW_TEST") == 0) { startRawTest(); return; }
    if (std::strcmp(command, "RAW_STOP") == 0) { stopRawTest(); return; }
    if (rawTestActive) { Serial1.println("RAW,ERROR,BUSY_USE_RAW_STOP"); return; }
    if (std::strcmp(command, "CANCEL") == 0) {
        if (!calibrationActive()) { Serial1.println("CAL,ERROR,NO_ACTIVE_SESSION"); return; }
        setCalibrationState(CalibrationState::IDLE);
        Serial1.println("CAL,CANCELLED");
        resetMeasurementState();
        return;
    }
    if (std::strcmp(command, "CALIBRATE") == 0) { startManualCalibration(); return; }
    if (std::strcmp(command, "CLEAR_CAL") == 0) {
        if (calibrationActive()) { Serial1.println("CAL,ERROR,BUSY_USE_CANCEL"); return; }
        if (clearStoredCalibration()) {
            calibrationComplete = false;
            calibrationFactor = 0;
            direction = 0;
            setCalibrationState(CalibrationState::IDLE);
            Serial1.println("CAL,CLEARED");
            resetMeasurementState();
        } else Serial1.println("CAL,ERROR,FLASH_CLEAR_FAILED");
        return;
    }
    if (calibrationState == CalibrationState::WAIT_WEIGHT_INPUT) {
        float weight = 0;
        if (!parseReferenceWeight(command, weight)) {
            Serial1.println("CAL,ERROR,INVALID_WEIGHT");
            Serial1.println("Enter decimal grams > 0 within configured maximum. Example: 200 or 250.5");
            return;
        }
        referenceWeight = weight;
        Serial1.print("CAL,WEIGHT_SET,"); Serial1.println(referenceWeight, 3);
        Serial1.println("Remove all objects from the scale.");
        Serial1.println("CAL,TARE_START");
        Serial1.println("Empty scale now. Sampling starts in 5 seconds; CANCEL aborts.");
        setCalibrationState(CalibrationState::TARING);
        return;
    }
    if (std::strcmp(command, "OK") == 0 && calibrationState == CalibrationState::WAIT_LOAD) {
        setCalibrationState(CalibrationState::MEASURING);
        Serial1.println("CAL,MEASURING");
        // WAIT_LOAD intentionally takes no samples. The ready conversion may
        // predate placement, so clock it out AFTER OK and use fresh conversions.
        if (scale.isReady() && scale.readRaw() == HX711::READ_ERROR)
            failCalibration("HX711_READ_FAILED");
        return;
    }
    Serial1.println("CAL,ERROR,COMMAND_NOT_ALLOWED");
    if (calibrationState == CalibrationState::WAIT_LOAD)
        Serial1.println("Place reference weight, then type OK. Or use CANCEL, STATUS, HELP.");
    else Serial1.println("Use HELP for commands.");
}

void processSerialCommands() {
    // Bound work per loop even if an external sender floods UART.
    for (uint8_t budget = 0; budget < 64 && Serial1.available() > 0; ++budget) {
        const char received = static_cast<char>(Serial1.read());
        if (received == '\r' || received == '\n') {
            if (commandOverflow) Serial1.println("CAL,ERROR,COMMAND_TOO_LONG_OR_INVALID");
            else if (commandLength > 0) {
                commandBuffer[commandLength] = '\0';
                handleCommand(commandBuffer);
            }
            commandLength = 0;
            commandOverflow = false;
        } else if (!commandOverflow) {
            if (received < 32 || received > 126 || commandLength >= COMMAND_BUFFER_SIZE - 1) {
                commandOverflow = true; // Discard ENTIRE line; never execute a suffix.
            } else commandBuffer[commandLength++] = received;
        }
    }
}

void updateCalibration() {
    if (!calibrationActive()) return;
    const uint32_t now = millis();
    const uint32_t elapsed = static_cast<uint32_t>(now - calibrationStateAt);
    if (elapsed >= CALIBRATION_TIMEOUT_MS) { failCalibration("SESSION_TIMEOUT"); return; }
    if (calibrationState == CalibrationState::SAVING) {
        // Drain queued UART before commit, preserving the bounded parser budget.
        // CANCEL can still abort this state until the synchronous write begins.
        if (Serial1.available() > 0) return;
        if (!saveCalibration(candidateFactor, candidateDirection)) { failCalibration("FLASH_SAVE_FAILED"); return; }
        calibrationFactor = candidateFactor;
        direction = candidateDirection;
        zeroOffset = candidateOffset;
        calibrationComplete = true;
        tareComplete = true;
        Serial1.print("CAL,RESULT,WEIGHT_G="); Serial1.println(referenceWeight, 3);
        Serial1.print("CAL,RESULT,ZERO_OFFSET="); Serial1.println(static_cast<long>(zeroOffset));
        Serial1.print("CAL,RESULT,CAL_FACTOR="); Serial1.println(calibrationFactor, 6);
        Serial1.print("CAL,RESULT,DIRECTION="); Serial1.println(static_cast<int>(direction));
        Serial1.println("CAL,SAVED");
        setCalibrationState(CalibrationState::COMPLETED);
        Serial1.println("CAL,COMPLETED");
        markHx711Healthy();
        sendReady();
        resetMeasurementState();
        return;
    }
    const bool taring = calibrationState == CalibrationState::TARING;
    if (!taring && calibrationState != CalibrationState::MEASURING) return;
    if (taring && elapsed < TARE_SETTLE_MS) {
        // HX711 holds a ready conversion until clocked out. Discard readings
        // while the user removes objects, rather than mixing an old load into tare.
        if (scale.isReady()) scale.readRaw();
        calibrationLastReadyAt = now;
        return;
    }
    if (taring && elapsed >= TARE_SETTLE_MS + TARE_STABILITY_TIMEOUT_MS) {
        if (calibrationSampleCount > 0) reportTareStats();
        failCalibration(calibrationSampleCount == TARE_SAMPLES ? "TARE_UNSTABLE" : "INSUFFICIENT_SAMPLES");
        return;
    }
    if (!taring && elapsed >= CALIBRATION_SAMPLE_TIMEOUT_MS) {
        failCalibration("INSUFFICIENT_SAMPLES"); return;
    }
    // No waiting on HX711 during interactive calibration: poll once per loop.
    if (!scale.isReady()) {
        if (static_cast<uint32_t>(now - calibrationLastReadyAt) >= 1000U)
            failCalibration(taring ? "TARE_HX711_TIMEOUT" : "HX711_TIMEOUT");
        return;
    }
    const int32_t raw = scale.readRaw(); // Already ready; driver still has 250 ms fallback.
    if (raw == HX711::READ_ERROR) { failCalibration("HX711_READ_FAILED"); return; }
    calibrationLastReadyAt = millis();
    if (raw <= -8388608L || raw >= 8388607L) { failCalibration("HX711_SATURATED"); return; }
    if (taring) {
        tareRawWindow[tareRawIndex] = raw;
        tareRawIndex = static_cast<uint8_t>((tareRawIndex + 1U) % TARE_SAMPLES);
        if (calibrationSampleCount < TARE_SAMPLES) ++calibrationSampleCount;
        calibrationMin = calibrationMax = tareRawWindow[0];
        calibrationSum = 0;
        for (uint8_t i = 0; i < calibrationSampleCount; ++i) {
            const int32_t sample = tareRawWindow[i];
            if (sample < calibrationMin) calibrationMin = sample;
            if (sample > calibrationMax) calibrationMax = sample;
            calibrationSum += sample;
        }
        if (static_cast<uint32_t>(now - tareLastStatsAt) >= 1000U) reportTareStats();
        if (calibrationSampleCount < TARE_SAMPLES ||
            static_cast<int64_t>(calibrationMax) - calibrationMin > CALIBRATION_STABLE_RANGE_COUNTS)
            return; // Wait for the transient to leave the window; CANCEL stays responsive.
    } else {
        loadedRawWindow[calibrationSampleCount] = raw;
        if (calibrationSampleCount == 0) calibrationMin = calibrationMax = raw;
        if (raw < calibrationMin) calibrationMin = raw;
        if (raw > calibrationMax) calibrationMax = raw;
        calibrationSum += raw;
        ++calibrationSampleCount;
        if (static_cast<int64_t>(calibrationMax) - calibrationMin > CALIBRATION_STABLE_RANGE_COUNTS) {
            Serial1.print("CAL,LOAD_STATS,RANGE=");
            Serial1.print(static_cast<long>(static_cast<int64_t>(calibrationMax) - calibrationMin));
            Serial1.print(",LIMIT="); Serial1.println(static_cast<long>(CALIBRATION_STABLE_RANGE_COUNTS));
            failCalibration("UNSTABLE_WEIGHT"); return;
        }
    }
    const uint8_t required = taring ? TARE_SAMPLES : CALIBRATION_SAMPLES;
    if (!taring && calibrationSampleCount % 5 == 0) {
        Serial1.print("CAL,SAMPLES,"); Serial1.print(calibrationSampleCount);
        Serial1.print(","); Serial1.println(required);
        Serial1.print("CAL,LOAD_STATS,RANGE=");
        Serial1.print(static_cast<long>(static_cast<int64_t>(calibrationMax) - calibrationMin));
        Serial1.print(",LIMIT="); Serial1.println(static_cast<long>(CALIBRATION_STABLE_RANGE_COUNTS));
    }
    if (calibrationSampleCount < required) return;
    const int32_t average = static_cast<int32_t>(calibrationSum / required);
    if (taring) {
        candidateOffset = average; // Do not modify official offset until save succeeds.
        candidateTareRange = calibrationMax - calibrationMin;
        const SampleQuality quality = sampleQuality(tareRawWindow, TARE_SAMPLES, tareRawIndex);
        candidateTareMeanVariance = quality.meanVariance;
        candidateTareDrift = quality.halfDrift;
        Serial1.println("CAL,TARE_OK");
        Serial1.print("CAL,PLACE_WEIGHT,"); Serial1.println(referenceWeight, 3);
        Serial1.print("Place the "); Serial1.print(referenceWeight, 3);
        Serial1.println(" g reference weight on scale.");
        Serial1.println("Type OK when the weight is stable.");
        setCalibrationState(CalibrationState::WAIT_LOAD);
        return;
    }
    const int64_t delta = static_cast<int64_t>(average) - candidateOffset;
    const int64_t magnitude = delta < 0 ? -delta : delta;
    Serial1.print("CAL,REFERENCE,WEIGHT_G="); Serial1.print(referenceWeight, 3);
    Serial1.print(",TARE_MEAN_RAW="); Serial1.print(static_cast<long>(candidateOffset));
    Serial1.print(",LOADED_MEAN_RAW="); Serial1.print(static_cast<long>(average));
    Serial1.print(",DELTA_COUNTS="); Serial1.print(static_cast<long>(delta));
    Serial1.print(",COUNTS_PER_GRAM=");
    Serial1.println(static_cast<float>(magnitude) / referenceWeight, 4);
    if (magnitude <= LOAD_DETECTION_THRESHOLD_COUNTS) { failCalibration("LOW_SIGNAL"); return; }
    const int32_t loadRange = calibrationMax - calibrationMin;
    const int32_t noiseRange = loadRange > candidateTareRange ? loadRange : candidateTareRange;
    Serial1.print("CAL,SIGNAL,DELTA_COUNTS="); Serial1.print(static_cast<long>(delta));
    Serial1.print(",NOISE_COUNTS="); Serial1.print(static_cast<long>(noiseRange));
    Serial1.print(",RAW_RANGE_PERCENT=");
    Serial1.println(100.0f * static_cast<float>(noiseRange) / static_cast<float>(magnitude), 2);
    const SampleQuality loadedQuality = sampleQuality(loadedRawWindow, CALIBRATION_SAMPLES, 0);
    // Estimate the uncertainty of the difference of the two MEANS, rather
    // than treating a peak-to-peak raw range as the error of an averaged value.
    const float mean3se = 3.0f * std::sqrt(candidateTareMeanVariance + loadedQuality.meanVariance);
    const float allowed = static_cast<float>(magnitude) * MAX_CALIBRATION_MEAN_ERROR_FRACTION;
    Serial1.print("CAL,QUALITY,MEAN_3SE_COUNTS="); Serial1.print(mean3se, 2);
    Serial1.print(",MEAN_3SE_PERCENT=");
    Serial1.print(100.0f * mean3se / static_cast<float>(magnitude), 2);
    Serial1.print(",TARE_DRIFT_COUNTS="); Serial1.print(candidateTareDrift, 2);
    Serial1.print(",LOAD_DRIFT_COUNTS="); Serial1.print(loadedQuality.halfDrift, 2);
    Serial1.println(",LIMIT_PERCENT=2.00");
    // Averaging must not hide motion or slow drift: compare chronological halves.
    if (candidateTareDrift > allowed || loadedQuality.halfDrift > allowed) {
        Serial1.println("Raw signal is drifting. Keep the scale empty and still during tare; let the reference settle before OK.");
        failCalibration("UNSTABLE_WEIGHT"); return;
    }
    if (mean3se > allowed) {
        Serial1.println("Mean signal uncertainty too high. Use a heavier known weight within capacity or reduce vibration/noise.");
        failCalibration("HIGH_RELATIVE_NOISE"); return;
    }
    const float factor = static_cast<float>(magnitude) / referenceWeight;
    const int8_t polarity = delta > 0 ? 1 : -1;
    if (!std::isfinite(factor) || factor < MIN_VALID_CALIBRATION_FACTOR ||
        factor > MAX_VALID_CALIBRATION_FACTOR) { failCalibration("FACTOR_OUT_OF_RANGE"); return; }
    candidateFactor = factor;
    candidateDirection = polarity;
    setCalibrationState(CalibrationState::SAVING);
    Serial1.println("CAL,SAVING");
}
}  // namespace

void setup() {
    // =========================
    // UART INIT
    // =========================

    Serial1.setTx(PA9);
    Serial1.setRx(PA10);
    Serial1.begin(SERIAL_BAUD);

    delay(500);

    if (DEBUG_LOG) {
        Serial1.println();
        Serial1.println("================================");
        Serial1.println(" STM32F103 + HX711 WEIGHT TEST ");
        Serial1.println("================================");
    }

    // =========================
    // HX711 INIT
    // =========================

    scale.begin();

    const bool calibrationLoaded = loadCalibration();
    calibrationComplete = calibrationLoaded;
    Serial1.println(calibrationLoaded ? "CAL,LOADED" : "CALIBRATION_REQUIRED");
    if (calibrationLoaded) {
        if (DEBUG_LOG) {
            Serial1.println("Calibration loaded from Flash.");
            Serial1.print("Calibration factor: ");
            Serial1.println(calibrationFactor, 2);
            Serial1.print("Direction: ");
            Serial1.println(static_cast<int>(direction));
        }
    } else if (DEBUG_LOG) {
        Serial1.println("No valid calibration found in Flash.");
    }

    if (!tareScale()) {
        if (DEBUG_LOG) {
            Serial1.println("Fix the connection, keep the scale empty, then reset STM32.");
        }
        return;
    }

    if (calibrationLoaded) {
        calibrationComplete = true;
        sendReady();
        setState(ScaleState::EMPTY);
    } else {
        Serial1.println("CALIBRATION_REQUIRED");
        Serial1.println("Type CALIBRATE to begin, or HELP for commands.");
    }
}

void loop() {
    processSerialCommands();
    if (rawTestActive) {
        updateRawTest();
        return;
    }
    if (calibrationActive()) {
        updateCalibration();
        return;
    }

    const uint32_t now = millis();

    if (static_cast<uint32_t>(now - lastSampleAt) <
        SAMPLE_INTERVAL_MS) {
        return;
    }

    lastSampleAt = now;

    if (!tareComplete) {
        reportHx711Error();
        return;
    }

    if (!calibrationComplete) return;

    // =========================
    // READ HX711
    // =========================

    const int32_t raw = scale.readAverage(MEASURE_SAMPLES);

    if (raw == HX711::READ_ERROR) {
        reportHx711Error();
        return;
    }
    markHx711Healthy();

    // =========================
    // RAW -> GRAM
    // =========================

    // The detected direction makes added load positive for either wiring polarity.
    float weight =
        static_cast<float>(direction) *
        static_cast<float>(static_cast<int64_t>(raw) -
                           static_cast<int64_t>(zeroOffset)) /
        calibrationFactor;

    // =========================
    // ZERO DEAD BAND
    // =========================

    if (weight > -ZERO_THRESHOLD_GRAMS &&
        weight < ZERO_THRESHOLD_GRAMS) {
        weight = 0.0f;
    }

    updateScaleState(weight);
    updateAutoZero(weight, raw);

    // =========================
    // OUTPUT
    // =========================

    if (DEBUG_LOG) {
        Serial1.print("RAW: ");
        Serial1.print(static_cast<long>(raw));
        Serial1.print(" | Weight: ");
        Serial1.print(weight, 1);
        Serial1.print(" g | State: ");
        Serial1.println(stateName(scaleState));
    }
}
