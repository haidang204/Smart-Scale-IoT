#pragma once

#include <Arduino.h>
#include <stdint.h>
#include <limits.h>

class HX711 {
public:
    static constexpr int32_t READ_ERROR = INT32_MIN;

    HX711(uint32_t dataPin,
          uint32_t clockPin,
          uint32_t timeoutMs = 1000U);

    void begin();

    bool isReady() const;

    int32_t readRaw();

    int32_t readAverage(uint8_t samples);

private:
    uint32_t dataPin_;
    uint32_t clockPin_;
    uint32_t timeoutMs_;
};