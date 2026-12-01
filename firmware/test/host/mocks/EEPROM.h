#pragma once
#include <cstring>
#include <cstdint>
extern uint8_t mockFlash[1024], mockBuffer[1024];
extern int mockWrites, mockFailedWrites;
inline void eeprom_buffer_fill() { std::memcpy(mockBuffer,mockFlash,1024); }
inline void eeprom_buffered_write_byte(uint32_t pos, uint8_t v) { mockBuffer[pos]=v; }
inline void eeprom_buffer_flush() {
    ++mockWrites;
    if (mockFailedWrites) { --mockFailedWrites; std::memset(mockFlash,0xff,1024); }
    else std::memcpy(mockFlash,mockBuffer,1024);
}
struct MockEEPROM {
    template<class T> T& get(int address,T& result) { std::memcpy(&result,mockFlash+address,sizeof(T)); return result; }
};
extern MockEEPROM EEPROM;
