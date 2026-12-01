#include <cassert>
#include <iostream>
#include <vector>
#include "../../src/main.cpp"
uint32_t mockNow=0;
MockSerial Serial1;
MockEEPROM EEPROM;
uint8_t mockFlash[1024], mockBuffer[1024];
int mockWrites=0, mockFailedWrites=0;
std::deque<int32_t> mockRaw;
bool mockReady=true;
int mockReads=0;
HX711::HX711(uint32_t d,uint32_t c,uint32_t t):dataPin_(d),clockPin_(c),timeoutMs_(t) {}
void HX711::begin() { (void)dataPin_; (void)clockPin_; (void)timeoutMs_; }
bool HX711::isReady() const { return mockReady; }
int32_t HX711::readRaw() { ++mockReads; if(mockRaw.empty()) return 10000; auto v=mockRaw.front(); mockRaw.pop_front(); return v; }
int32_t HX711::readAverage(uint8_t n) { int64_t sum=0; for(int i=0;i<n;++i) { auto r=readRaw(); if(r==READ_ERROR)return r; sum+=r; } return sum/n; }

int checks=0;
#define CHECK(expr) do { ++checks; if(!(expr)) { std::cerr << "FAIL line " << __LINE__ << ": " #expr "\n"; std::exit(1); } } while(0)
bool contains(const char* s) { return Serial1.output.find(s)!=std::string::npos; }
void reset(bool old=false) {
    rawTestActive=false; mockNow=100; mockRaw.clear(); mockReady=true; mockReads=0;
    mockWrites=0; mockFailedWrites=0; std::memset(mockFlash,0xff,1024);
    Serial1.input.clear(); Serial1.output.clear(); commandLength=0; commandOverflow=false;
    calibrationState=CalibrationState::IDLE; calibrationComplete=old; tareComplete=true;
    calibrationFactor=old ? 100.f:0.f; direction=old ? 1:0; zeroOffset=10000;
    referenceWeight=0; hx711ErrorActive=false;
    resetMeasurementState(); Serial1.output.clear();
    if(old) { CHECK(saveCalibration(100,1)); mockWrites=0; }
}
void uart(const std::string& s) {
    Serial1.input+=s;
    while(Serial1.available()) processSerialCommands();
}
void samples(int32_t raw,int count) {
    for(int i=0;i<count;++i) { mockNow+=100; mockRaw.push_back(raw); updateCalibration(); }
    if(calibrationState==CalibrationState::SAVING) loop();
}
void beginLoad(const char* grams="200") {
    uart("CALIBRATE\r\n"); CHECK(calibrationState==CalibrationState::WAIT_WEIGHT_INPUT);
    CHECK(mockReads==0); uart(std::string(grams)+"\n");
    CHECK(calibrationState==CalibrationState::TARING);
    mockNow+=TARE_SETTLE_MS; samples(10000,TARE_SAMPLES);
    CHECK(calibrationState==CalibrationState::WAIT_LOAD);
    const int reads=mockReads;
    for(int i=0;i<10;++i) updateCalibration();
    CHECK(mockReads==reads); CHECK(mockWrites==0);
}
void successful(const char* grams,float mass,int sign) {
    reset(); beginLoad(grams); uart("OK\n");
    samples(10000+sign*static_cast<int32_t>(mass*100),CALIBRATION_SAMPLES);
    CHECK(calibrationState==CalibrationState::COMPLETED);
    CHECK(calibrationComplete && tareComplete); CHECK(mockWrites==1);
    CHECK(std::fabs(calibrationFactor-100)<0.001f); CHECK(direction==sign);
    CHECK(contains("CAL,SAVED\nCAL,COMPLETED")); CHECK(contains("CAL,SAMPLES,20,20"));
    CHECK(contains("CAL,RESULT,ZERO_OFFSET=10000"));
    calibrationFactor=0; direction=0; CHECK(loadCalibration());
    CHECK(calibrationFactor==100 && direction==sign);
    // Real loop after calibration must still emit original protocol exactly.
    Serial1.output.clear(); mockNow+=250;
    for(int i=0;i<6;++i) { for(int j=0;j<3;++j) mockRaw.push_back(10000+sign*static_cast<int32_t>(mass*100)); mockNow+=250; loop(); }
    CHECK(contains("STATE,MOVING\n")); CHECK(contains("STATE,STABLE\n"));
    std::ostringstream expected; expected << "WEIGHT," << std::fixed << std::setprecision(1) << mass << ",STABLE\n";
    CHECK(Serial1.output.find(expected.str())!=std::string::npos);
    mockNow+=250; loop(); CHECK(contains("STATE,EMPTY\n"));
}
void rawTick(int32_t value) {
    mockNow+=RAW_TEST_INTERVAL_MS;
    mockRaw.push_back(value);
    loop();
}
void testRawDiagnostics() {
    reset(true);
    uint8_t beforeFlash[sizeof(mockFlash)]; std::memcpy(beforeFlash,mockFlash,sizeof(mockFlash));
    uart("RAW_TEST\r\n"); CHECK(rawTestActive && rawTestBaseline==10000 && mockWrites==0);
    CHECK(contains("RAW,START,INTERVAL_MS=250") && contains("GAIN_REQUESTED=128"));
    mockRaw.push_back(50000); loop(); // Pending conversion must not contaminate statistics.
    CHECK(mockReads==1 && rawTestCount==0 && rawTestBaseline==10000);
    loop(); CHECK(mockReads==1); // No busy reading between timed outputs.
    for(int i=0;i<20;++i) rawTick(10000);
    CHECK(contains("RAW=10000,DELTA=0,SAMPLES=20,MIN=10000,MAX=10000,RANGE=0,MEAN=10000.00,STDDEV=0.00"));
    Serial1.output.clear();
    for(int i=0;i<20;++i) rawTick(7173);
    CHECK(contains("RAW=7173,DELTA=-2827,SAMPLES=20,MIN=7173,MAX=7173,RANGE=0,MEAN=7173.00,STDDEV=0.00"));
    Serial1.output.clear();
    for(int i=0;i<20;++i) rawTick(10000);
    CHECK(contains("RAW=10000,DELTA=0,SAMPLES=20,MIN=10000,MAX=10000,RANGE=0,MEAN=10000.00,STDDEV=0.00"));
    for(int i=0;i<20;++i) rawTick(i%2 ? 10100:9900);
    CHECK(contains("RANGE=200,MEAN=10000.00,STDDEV=102.60"));
    CHECK(!contains("STATE,") && !contains("WEIGHT,"));
    CHECK(zeroOffset==10000 && calibrationFactor==100 && direction==1 && tareComplete && calibrationComplete);
    CHECK(mockWrites==0 && std::memcmp(beforeFlash,mockFlash,sizeof(mockFlash))==0);
    uart("STATUS\nHELP\rRAW_TEST\nCALIBRATE\nCLEAR_CAL\nCANCEL\nOK\n");
    CHECK(rawTestActive && contains("MODE=RAW_TEST") && contains("RAW,ERROR,ALREADY_ACTIVE"));
    CHECK(contains("RAW,ERROR,BUSY_USE_RAW_STOP") && mockWrites==0 && rawTestBaseline==10000);
    mockReady=false; mockNow+=1000; loop(); CHECK(contains("RAW,ERROR,HX711_TIMEOUT"));
    const auto afterError=Serial1.output.size(); loop(); CHECK(Serial1.output.size()==afterError);
    CHECK(rawTestActive && rawTestCount==0 && zeroOffset==10000);
    mockReady=true; rawTick(7173); CHECK(rawTestCount==1 && !rawTestErrorActive);
    uart("RAW_STOP\r\n"); CHECK(!rawTestActive && contains("RAW,STOPPED"));
    CHECK(zeroOffset==10000 && calibrationFactor==100 && direction==1 && mockWrites==0);
    CHECK(std::memcmp(beforeFlash,mockFlash,sizeof(mockFlash))==0);
    Serial1.output.clear();
    for(int i=0;i<6;++i) { for(int j=0;j<3;++j) mockRaw.push_back(30000); mockNow+=250; loop(); }
    CHECK(contains("STATE,MOVING\n") && contains("STATE,STABLE\n") && contains("WEIGHT,200.0,STABLE\n"));
    reset(); tareComplete=false; uart("RAW_TEST\n"); loop(); rawTick(20000);
    CHECK(contains("RAW,BASELINE,VALID=0,OFFSET=NA") && contains("RAW=20000,DELTA=NA"));
    CHECK(!tareComplete && !calibrationComplete && mockWrites==0);
    uart("RAW_STOP\n"); CHECK(!rawTestActive && !tareComplete);
    reset(true); uart("CALIBRATE\nRAW_TEST\n");
    CHECK(calibrationState==CalibrationState::WAIT_WEIGHT_INPUT && !rawTestActive);
    CHECK(contains("RAW,ERROR,CALIBRATION_BUSY_USE_CANCEL") && mockReads==0 && mockWrites==0);
    reset(true); uart("RAW_TEST\n"); loop(); rawTick(HX711::READ_ERROR);
    CHECK(contains("RAW,ERROR,HX711_READ_FAILED") && mockWrites==0);
    reset(true); uart("RAW_TEST\n"); loop(); rawTick(8388607);
    CHECK(contains("RAW,ERROR,HX711_SATURATED") && rawTestCount==0 && mockWrites==0);
    reset(true); mockNow=UINT32_MAX-100; uart("RAW_TEST\n"); loop(); rawTick(10020);
    CHECK(contains("RAW=10020,DELTA=20") && rawTestCount==1);
    uart("RAW_STOP\n");
}
int main() {
    for(const auto& entry: std::vector<std::pair<const char*,float>>{{"100",100},{"150",150},{"200",200},{"250.5",250.5}})
        for(int sign:{1,-1}) successful(entry.first,entry.second,sign);
    reset(); uart("CALIBRATE\n");
    for(const auto& value: {"-1","0","0.0","NaN","nan","Infinity","inf","200x","200 g","5000.1","1e3",".","1.2.3"," 200","200 ","+200","99999999999999999999999999999999999999999999999999999"}) {
        uart(std::string(value)+"\n"); CHECK(calibrationState==CalibrationState::WAIT_WEIGHT_INPUT); CHECK(mockReads==0 && mockWrites==0);
    }
    CHECK(contains("CAL,ERROR,INVALID_WEIGHT"));
    uart("\n\r\nSTATUS\rHELP\n"); CHECK(contains("CAL=WAIT_WEIGHT_INPUT")); CHECK(contains("Commands:"));
    uart(std::string(70,'x')+"CANCEL\r\n"); CHECK(calibrationActive()); CHECK(contains("COMMAND_TOO_LONG"));
    uart("CANCEL\n"); CHECK(!calibrationActive()); CHECK(!calibrationComplete); CHECK(mockWrites==0);
    reset(); uart("OK\n"); CHECK(contains("COMMAND_NOT_ALLOWED")); CHECK(mockReads==0);
    for(auto state:{CalibrationState::WAIT_WEIGHT_INPUT,CalibrationState::TARING,CalibrationState::WAIT_LOAD,CalibrationState::MEASURING,CalibrationState::SAVING}) {
        reset(true); uart("CALIBRATE\n"); setCalibrationState(state); candidateOffset=123;
        uart("CANCEL\n"); CHECK(!calibrationActive()); CHECK(calibrationComplete && calibrationFactor==100 && zeroOffset==10000);
        CHECK(mockWrites==0); CHECK(loadCalibration());
    }
    reset(true); beginLoad(); uart("200\nCLEAR_CAL\nCALIBRATE\n");
    CHECK(calibrationState==CalibrationState::WAIT_LOAD && mockWrites==0);
    uart("OK\n"); samples(30000,3); samples(31000,1);
    CHECK(calibrationState==CalibrationState::ERROR); CHECK(contains("UNSTABLE_WEIGHT")); CHECK(mockWrites==0 && calibrationFactor==100);
    // A transient when removing the reference must not abort tare immediately.
    reset(); uart("CALIBRATE\n211\n"); mockNow+=5000; samples(10000,2); samples(11000,1);
    CHECK(calibrationState==CalibrationState::TARING); CHECK(mockWrites==0);
    samples(10000,TARE_SAMPLES-1); CHECK(calibrationState==CalibrationState::TARING);
    samples(10000,1); CHECK(calibrationState==CalibrationState::WAIT_LOAD);
    CHECK(candidateOffset==10000); CHECK(contains("CAL,TARE_STATS")); CHECK(!contains("TARE_UNSTABLE"));
    // Ready data captured before removing objects is clocked out during settling.
    reset(); uart("CALIBRATE\n211\n"); mockRaw.push_back(50000); mockNow+=1000; updateCalibration();
    CHECK(mockRaw.empty() && mockReads==1 && calibrationSampleCount==0);
    mockNow+=TARE_SETTLE_MS-1000; samples(10000,TARE_SAMPLES);
    CHECK(calibrationState==CalibrationState::WAIT_LOAD && candidateOffset==10000);
    // Persistent noise still fails with diagnostics, preserving old RAM and Flash.
    reset(true); uart("CALIBRATE\n211\n"); mockNow+=TARE_SETTLE_MS;
    for(int i=0;i<299;++i) samples(i%2 ? 11000 : 10000,1);
    CHECK(calibrationState==CalibrationState::TARING);
    mockNow+=100; updateCalibration();
    CHECK(contains("TARE_UNSTABLE")); CHECK(contains("RANGE=1000,LIMIT=300"));
    CHECK(mockWrites==0 && calibrationComplete && calibrationFactor==100 && zeroOffset==10000);
    CHECK(loadCalibration());
    // CANCEL also works after a noisy tare window has filled.
    reset(true); uart("CALIBRATE\n211\n"); mockNow+=TARE_SETTLE_MS;
    for(int i=0;i<60;++i) samples(i%2 ? 11000 : 10000,1);
    uart("CANCEL\n"); CHECK(calibrationState==CalibrationState::IDLE && mockWrites==0);
    // OK must discard a pending conversion from BEFORE the weight was placed.
    reset(); beginLoad("211"); mockRaw.push_back(10000); uart("OK\n");
    CHECK(mockRaw.empty() && calibrationSampleCount==0);
    samples(31100,CALIBRATION_SAMPLES);
    CHECK(calibrationState==CalibrationState::COMPLETED && calibrationFactor==100);
    // Reproduce the user's measured empty-scale range (240 counts), with both polarities.
    for(int sign:{1,-1}) {
        reset(true); uart("CALIBRATE\n211\n"); mockNow+=TARE_SETTLE_MS;
        for(int i=0;i<TARE_SAMPLES;++i) samples(-373933+(i%2 ? 120 : -120),1);
        CHECK(calibrationState==CalibrationState::WAIT_LOAD);
        CHECK(candidateOffset==-373933 && candidateTareRange==240 && mockWrites==0);
        CHECK(contains("RANGE=240,LIMIT=300"));
        uart("OK\n");
        for(int i=0;i<CALIBRATION_SAMPLES;++i) samples(-373933+sign*21100+(i%2 ? 120 : -120),1);
        CHECK(calibrationState==CalibrationState::COMPLETED && mockWrites==1);
        CHECK(calibrationFactor==100 && direction==sign);
    }
    // A raw range below 300 still cannot hide a weak reference signal.
    reset(true); beginLoad("200"); uart("OK\n");
    for(int i=0;i<CALIBRATION_SAMPLES;++i) samples(12000+(i%2 ? 100 : -100),1);
    CHECK(contains("HIGH_RELATIVE_NOISE")); CHECK(mockWrites==0 && calibrationFactor==100);
    // The same protection includes the measured noise of the empty-scale tare.
    reset(true); uart("CALIBRATE\n200\n"); mockNow+=TARE_SETTLE_MS;
    for(int i=0;i<TARE_SAMPLES;++i) samples(10000+(i%2 ? 120 : -120),1);
    uart("OK\n"); samples(12000,CALIBRATION_SAMPLES);
    CHECK(contains("HIGH_RELATIVE_NOISE")); CHECK(mockWrites==0 && calibrationFactor==100);
    // Synthetic windows match the screenshot's SUMMARY (not an actual raw replay):
    // 396 g, |delta|=2827, tare range=188, loaded range=162, independent small jitter.
    for(int sign:{1,-1}) {
        reset(true); uart("CALIBRATE\n396\n"); mockNow+=TARE_SETTLE_MS;
        for(int i=0;i<TARE_SAMPLES;++i) {
            const int jitter = i==0 ? -94 : i==1 ? 94 : (i%2 ? 25 : -25);
            samples(-373400+jitter,1);
        }
        CHECK(calibrationState==CalibrationState::WAIT_LOAD && candidateTareRange==188);
        uart("OK\n");
        for(int i=0;i<CALIBRATION_SAMPLES;++i) {
            const int jitter = i==0 ? -81 : i==1 ? 81 : (i%2 ? 20 : -20);
            samples(-373400+sign*2827+jitter,1);
        }
        CHECK(calibrationState==CalibrationState::COMPLETED && mockWrites==1);
        CHECK(std::fabs(calibrationFactor-2827.f/396.f)<0.0001f && direction==sign);
        CHECK(contains("RAW_RANGE_PERCENT=6.65") && contains("CAL,QUALITY,MEAN_3SE_COUNTS="));
    }
    // Drift is unsafe even when averaging makes the estimated random error small.
    reset(true); beginLoad("396"); uart("OK\n");
    for(int i=0;i<CALIBRATION_SAMPLES;++i) samples(12827+(i<10 ? -60 : 60),1);
    CHECK(contains("UNSTABLE_WEIGHT") && mockWrites==0 && calibrationFactor==100);
    // Tare's circular buffer must preserve chronological halves after wrapping.
    reset(true); uart("CALIBRATE\n396\n"); mockNow+=TARE_SETTLE_MS; samples(60000,1);
    for(int i=0;i<TARE_SAMPLES;++i) samples(10000+5*i,1);
    CHECK(calibrationState==CalibrationState::WAIT_LOAD && candidateTareDrift==125.f);
    uart("OK\n"); samples(candidateOffset+2827,CALIBRATION_SAMPLES);
    CHECK(contains("UNSTABLE_WEIGHT") && mockWrites==0 && calibrationFactor==100);
    int32_t largeDc[TARE_SAMPLES];
    for(auto& value:largeDc) value=8388606;
    auto quality=sampleQuality(largeDc,TARE_SAMPLES,0);
    CHECK(quality.meanVariance==0 && quality.halfDrift==0);
    for(auto& value:largeDc) value=-8000000;
    largeDc[0]-=100; largeDc[1]+=100;
    quality=sampleQuality(largeDc,TARE_SAMPLES,0);
    CHECK(std::fabs(quality.meanVariance-20000.f/(50.f*49.f))<0.001f);
    reset(true); beginLoad(); uart("OK\n"); samples(10000,20);
    CHECK(contains("LOW_SIGNAL")); CHECK(mockWrites==0 && calibrationComplete);
    reset(); beginLoad(); uart("OK\n"); mockReady=false; mockNow+=1000; updateCalibration();
    CHECK(contains("HX711_TIMEOUT")); CHECK(!calibrationComplete && mockWrites==0);
    reset(); uart("CALIBRATE\n200\n"); mockNow+=5000; updateCalibration(); mockReady=false; mockNow+=1000; updateCalibration();
    CHECK(contains("TARE_HX711_TIMEOUT")); CHECK(mockWrites==0);
    reset(); beginLoad(); uart("OK\n"); samples(HX711::READ_ERROR,1); CHECK(contains("HX711_READ_FAILED"));
    reset(); beginLoad(); uart("OK\n"); samples(8388607,1); CHECK(contains("HX711_SATURATED"));
    reset(); beginLoad(); mockNow+=120000; updateCalibration(); CHECK(contains("SESSION_TIMEOUT")); CHECK(mockWrites==0);
    reset(); beginLoad(); uart("OK\n"); mockNow+=15000; updateCalibration(); CHECK(contains("INSUFFICIENT_SAMPLES"));
    reset(true); beginLoad(); uart("OK\n"); mockFailedWrites=1; samples(50000,20);
    CHECK(contains("FLASH_SAVE_FAILED")); CHECK(!contains("CAL,SAVED")); CHECK(calibrationFactor==100 && zeroOffset==10000);
    CHECK(loadCalibration()); CHECK(calibrationFactor==100); CHECK(mockWrites==2);
    reset(true); beginLoad(); uart("OK\n"); samples(30000,19); Serial1.input="CANCEL\n"; samples(30000,1);
    CHECK(contains("CAL,CANCELLED")); CHECK(mockWrites==0);
    reset(true); beginLoad(); // Emulate a reboot before saving: reload Flash via actual setup.
    calibrationState=CalibrationState::IDLE; calibrationComplete=false; calibrationFactor=0;
    setup(); CHECK(calibrationComplete && calibrationFactor==100); CHECK(calibrationState==CalibrationState::IDLE);
    reset(true); uart("CLEAR_CAL\n"); CHECK(!calibrationComplete && !loadCalibration()); CHECK(mockWrites==1);
    reset(); CalibrationData invalid={}; invalid.magic=CALIBRATION_MAGIC; invalid.direction=1;
    invalid.calibrationFactor=std::nanf(""); invalid.checksum=calculateChecksum(invalid); CHECK(!isCalibrationValid(invalid));
    testRawDiagnostics();
    std::cout << "PASS: " << checks << " checks (actual firmware logic, mocked UART/HX711/Flash).\n";
}
