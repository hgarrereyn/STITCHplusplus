// Fuzzer driver: hands control to the LibAFL engine (libstitch_engine.a).
extern "C" int stitch_engine_main(int argc, char** argv);
extern "C" void stitch_enter_engine(void);  // runtime.cpp
int main(int argc, char** argv) {
    stitch_enter_engine();
    return stitch_engine_main(argc, argv);
}
