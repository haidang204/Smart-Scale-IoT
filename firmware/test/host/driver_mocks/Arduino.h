#pragma once
#include <cstdint>
constexpr int LOW=0, HIGH=1, INPUT=0, OUTPUT=1;
uint32_t millis();
void yield();
void pinMode(uint32_t pin, int mode);
void digitalWrite(uint32_t pin, int level);
int digitalRead(uint32_t pin);
void delayMicroseconds(uint32_t us);
void noInterrupts();
void interrupts();
