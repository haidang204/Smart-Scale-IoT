#include <iostream>
#include <deque>
#include <vector>
#include <cstdlib>
#include "../../src/hx711.cpp"

int checks=0;
#define CHECK(expr) do { ++checks; if(!(expr)) { std::cerr << "FAIL driver line " << __LINE__ << ": " #expr "\n"; std::exit(1); } } while(0)
uint32_t nowMs=0, waitRemaining=0, conversionPeriod=0, delaysUs=0;
std::deque<uint32_t> conversions;
std::vector<unsigned> completedPulses;
unsigned pulseCount=0, bitReads=0, irqEntries=0, irqExits=0;
bool clockHigh=false, irqDisabled=false;
uint32_t millis() { return nowMs; }
void yield() { ++nowMs; if(waitRemaining) --waitRemaining; }
void pinMode(uint32_t pin,int mode) { CHECK((pin==1 && mode==INPUT) || (pin==0 && mode==OUTPUT)); }
void noInterrupts() { CHECK(!irqDisabled); irqDisabled=true; ++irqEntries; }
void interrupts() { CHECK(irqDisabled); irqDisabled=false; ++irqExits; }
void delayMicroseconds(uint32_t us) { CHECK(us==1); delaysUs+=us; }
void digitalWrite(uint32_t pin,int level) {
    CHECK(pin==0);
    if(level==HIGH) {
        CHECK(!clockHigh && irqDisabled); clockHigh=true; ++pulseCount; CHECK(pulseCount<=25);
    } else {
        if(clockHigh && pulseCount==25) {
            CHECK(!conversions.empty());
            completedPulses.push_back(pulseCount); conversions.pop_front();
            pulseCount=0; waitRemaining=conversionPeriod;
        }
        clockHigh=false;
    }
}
int digitalRead(uint32_t pin) {
    CHECK(pin==1);
    if(!irqDisabled) return (!conversions.empty() && waitRemaining==0) ? LOW:HIGH;
    CHECK(!clockHigh && pulseCount>=1 && pulseCount<=24 && !conversions.empty());
    ++bitReads;
    return (conversions.front() >> (24-pulseCount)) & 1U;
}
void reset(HX711& sensor) {
    nowMs=waitRemaining=conversionPeriod=delaysUs=0;
    conversions.clear(); completedPulses.clear();
    pulseCount=bitReads=irqEntries=irqExits=0; clockHigh=irqDisabled=false;
    sensor.begin(); CHECK(!clockHigh);
}
void enqueue(int32_t value) { conversions.push_back(static_cast<uint32_t>(value)&0xffffffUL); }
int main() {
    HX711 sensor(1,0,250);
    for(int32_t value:{0,1,-1,2827,-2827,-373400,8388607,-8388608,0x123456}) {
        reset(sensor); enqueue(value);
        CHECK(sensor.isReady()); CHECK(sensor.readRaw()==value);
        CHECK(bitReads==24 && completedPulses.size()==1 && completedPulses[0]==25);
        CHECK(!irqDisabled && irqEntries==1 && irqExits==1 && !clockHigh && delaysUs==50);
    }
    reset(sensor); enqueue(-100); enqueue(-200); enqueue(-300); conversionPeriod=100;
    CHECK(sensor.readAverage(3)==-200); CHECK(nowMs==200);
    CHECK(bitReads==72 && completedPulses.size()==3);
    for(auto pulses:completedPulses) CHECK(pulses==25); // Every conversion requests A / gain 128.
    reset(sensor); CHECK(sensor.readAverage(0)==HX711::READ_ERROR); CHECK(bitReads==0 && nowMs==0);
    reset(sensor); CHECK(!sensor.isReady()); CHECK(sensor.readRaw()==HX711::READ_ERROR);
    CHECK(nowMs==250 && bitReads==0 && irqEntries==0 && !clockHigh);
    reset(sensor); enqueue(-373400); waitRemaining=200;
    CHECK(sensor.readRaw()==-373400 && nowMs==200);
    reset(sensor); enqueue(-373400); waitRemaining=400;
    CHECK(sensor.readRaw()==HX711::READ_ERROR && nowMs==250 && bitReads==0);
    CHECK(sensor.readRaw()==-373400 && nowMs==400); // Timeout did not manufacture a smaller raw value.
    reset(sensor); enqueue(1234);
    CHECK(sensor.readAverage(3)==HX711::READ_ERROR); CHECK(completedPulses.size()==1 && nowMs==250);
    reset(sensor); nowMs=UINT32_MAX-100; const uint32_t started=nowMs;
    CHECK(sensor.readRaw()==HX711::READ_ERROR); CHECK(static_cast<uint32_t>(nowMs-started)==250);
    std::cout << "PASS: " << checks << " driver checks (actual hx711.cpp, mocked GPIO/time).\n";
}
