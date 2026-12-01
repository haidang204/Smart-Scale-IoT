#pragma once
#include <cstdint>
#include <string>
#include <sstream>
#include <iomanip>
#include <deque>
constexpr uint32_t PA0=0, PA1=1, PA9=9, PA10=10;
extern uint32_t mockNow;
inline uint32_t millis() { return mockNow; }
inline void delay(uint32_t ms) { mockNow += ms; }
struct MockSerial {
    std::string input, output;
    void setTx(uint32_t) {} void setRx(uint32_t) {} void begin(uint32_t) {}
    int available() { return static_cast<int>(input.size()); }
    int read() { char c=input[0]; input.erase(0,1); return static_cast<unsigned char>(c); }
    void print(const char* s) { output += s; }
    void print(float f, int precision) {
        std::ostringstream s; s << std::fixed << std::setprecision(precision) << f; output += s.str();
    }
    template<class T> void print(T value) { std::ostringstream s; s << +value; output += s.str(); }
    void println() { output += '\n'; }
    template<class T> void println(T value) { print(value); println(); }
    void println(float value, int precision) { print(value,precision); println(); }
};
extern MockSerial Serial1;
