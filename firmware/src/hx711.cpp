#include "hx711.h"

HX711::HX711(uint32_t dataPin, uint32_t clockPin, uint32_t timeoutMs)
    : dataPin_(dataPin),
      clockPin_(clockPin),
      timeoutMs_(timeoutMs) {}

void HX711::begin() {
    pinMode(dataPin_, INPUT);
    pinMode(clockPin_, OUTPUT);

    // HX711 yêu cầu SCK LOW trong lúc chờ conversion.
    digitalWrite(clockPin_, LOW);
}

bool HX711::isReady() const {
    return digitalRead(dataPin_) == LOW;
}

int32_t HX711::readRaw() {
    const uint32_t waitStartedAt = millis();

    // Chờ HX711 có dữ liệu mới.
    while (!isReady()) {
        if (static_cast<uint32_t>(millis() - waitStartedAt) >= timeoutMs_) {
            return READ_ERROR;
        }

        yield();
    }

    uint32_t value = 0U;

    // Tránh interrupt chen vào giữa chuỗi clock HX711.
    noInterrupts();

    // Đọc 24 bit dữ liệu.
    for (uint8_t bit = 0; bit < 24U; ++bit) {
        digitalWrite(clockPin_, HIGH);
        delayMicroseconds(1);

        digitalWrite(clockPin_, LOW);
        delayMicroseconds(1);

        value = (value << 1U) |
                (digitalRead(dataPin_) == HIGH ? 1U : 0U);
    }

    // Pulse thứ 25:
    // Channel A, Gain 128 cho conversion tiếp theo.
    digitalWrite(clockPin_, HIGH);
    delayMicroseconds(1);

    digitalWrite(clockPin_, LOW);
    delayMicroseconds(1);

    interrupts();

    // Sign extension từ signed 24-bit sang signed 32-bit.
    if ((value & 0x00800000UL) != 0U) {
        value |= 0xFF000000UL;
    }

    return static_cast<int32_t>(value);
}

int32_t HX711::readAverage(uint8_t samples) {
    if (samples == 0U) {
        return READ_ERROR;
    }

    int64_t sum = 0;

    for (uint8_t i = 0; i < samples; ++i) {
        const int32_t raw = readRaw();

        if (raw == READ_ERROR) {
            return READ_ERROR;
        }

        sum += raw;
    }

    return static_cast<int32_t>(sum / samples);
}