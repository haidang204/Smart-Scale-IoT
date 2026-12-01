#pragma once

#include <Arduino.h>
#include <cstdint>
#include <limits>

class HX711 {
public:
    // This value is outside the range of a signed 24-bit HX711 sample.
    static constexpr int32_t READ_ERROR = INT32_MIN;

    HX711(uint32_t dataPin, uint32_t clockPin, uint32_t timeoutMs = 100U);

    void begin();
    bool isReady() const;
    int32_t readRaw();
    int32_t readAverage(uint8_t samples);

private:
    uint32_t dataPin_;
    uint32_t clockPin_;
    uint32_t timeoutMs_;
};
