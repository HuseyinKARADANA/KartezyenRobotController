#include <AccelStepper.h>

/* ====== Donanım Haritası ====== */
// DRIVER modu: (STEP, DIR)
AccelStepper stepX(AccelStepper::DRIVER, 2, 5);
AccelStepper stepY(AccelStepper::DRIVER, 3, 6);
AccelStepper stepZ(AccelStepper::DRIVER, 12, 13);
AccelStepper stepG(AccelStepper::DRIVER, 4, 7);   // Gripper (A)

const int EnablePin = 8;

/* ====== Başlangıç Parametreleri ====== */
// Jog adımları (X/Y daha büyük; kısa segment titremesini azaltır)
int STEP_DEFAULT_XY = 180;
int STEP_DEFAULT_Z  = 30;
int STEP_DEFAULT_G  = 50;

// Hız (step/s) ve ivme (step/s^2) – X/Y daha yumuşak
float VX_MAX = 600, AX = 600;
float VY_MAX = 600, AY = 600;

// Z/G aynı kalsın
float VZ_MAX = 1000, AZ = 1500;
float VG_MAX = 1000, AG = 1500;

// Min STEP darbe genişliği (µs)
const uint8_t MIN_PULSE_US = 4;

/* ==== X/Y için yumuşak yaklaşım (pseudo S-curve) ==== */
// Hedeften şu kadar adım kala hız/ivme düşür (yaklaşım mesafesi)
long SCURVE_DIST = 400;         // steps
// Yaklaşımda taban çarpanı (0.25–0.6 arası deneyebilirsin)
// Örn 0.4 => yaklaşımda hız & ivme, tepe değerlerin en az %40'ına iner
float SOFT_MIN_FRAC = 0.40f;

// Çok düşük hızlarda ilk kalkışı yumuşat (jerk etkisini azalt)
float START_SPEED_FRAC = 0.25f; // tepe hızın %25'ine kadar düşük ivme kullan

/* ====== Seri Komut Tamponu (Non-blocking) ====== */
String cmdBuf;

void setup() {
  Serial.begin(115200);

  // Enable pin’ini AccelStepper’a tanıt
  stepX.setEnablePin(EnablePin);
  stepY.setEnablePin(EnablePin);
  stepZ.setEnablePin(EnablePin);
  stepG.setEnablePin(EnablePin);

  // Min pulse width (bazı sürücüler için kritik)
  stepX.setMinPulseWidth(MIN_PULSE_US);
  stepY.setMinPulseWidth(MIN_PULSE_US);
  stepZ.setMinPulseWidth(MIN_PULSE_US);
  stepG.setMinPulseWidth(MIN_PULSE_US);

  // Gerekirse STEP sinyalini terslemek stabilite verebilir:
  // stepX.setPinsInverted(true, false, false);
  // stepY.setPinsInverted(true, false, false);

  // Çıkışları aktif et (Enable LOW)
  stepX.enableOutputs();
  stepY.enableOutputs();
  stepZ.enableOutputs();
  stepG.enableOutputs();

  // Başlangıç hız/ivme
  stepX.setMaxSpeed(VX_MAX); stepX.setAcceleration(AX);
  stepY.setMaxSpeed(VY_MAX); stepY.setAcceleration(AY);
  stepZ.setMaxSpeed(VZ_MAX); stepZ.setAcceleration(AZ);
  stepG.setMaxSpeed(VG_MAX); stepG.setAcceleration(AG);

  Serial.println("READY");
}

void loop() {
  // Motorları mümkün olduğunca sık akıt
  serviceSteppers();

  // Seri girişi bloklamadan oku
  readSerialNonBlocking();
}

/* ====== Motor Servisi ====== */
// X/Y için pseudo S-curve uygulayıcı
inline void applySoftLimiter(AccelStepper& m, float baseMax, float baseAcc) {
  long rem = labs(m.distanceToGo()); // kalan mesafe (adım)
  float scale = 1.0f;

  if (rem <= SCURVE_DIST) {
    // 0..1 arası t = rem/SCURVE_DIST (yaklaştıkça t küçülür)
    float t = (SCURVE_DIST > 0) ? (float)rem / (float)SCURVE_DIST : 0.0f;
    // Quadratic ease-out benzeri: hız/ivme ölçeği yumuşak düşsün
    // scale = SOFT_MIN_FRAC + (1 - SOFT_MIN_FRAC) * t^2
    scale = SOFT_MIN_FRAC + (1.0f - SOFT_MIN_FRAC) * (t * t);
  }

  // Çok düşük hızlarda (kalkış anı) jerk'i azalt: ivmeyi daha da düşür
  float v = fabs(m.speed()); // anlık hız (step/s)
  float startCap = 1.0f;
  if (v < baseMax * START_SPEED_FRAC) {
    // hız küçükken ivme ölçeğini ~%70'e kadar düşür (ayarlanabilir)
    float k = (baseMax > 0.0f) ? (v / (baseMax * START_SPEED_FRAC)) : 0.0f; // 0..1
    startCap = 0.7f + 0.3f * k; // 0.7..1.0 arası
  }

  m.setMaxSpeed(baseMax * scale);
  m.setAcceleration(baseAcc * scale * startCap);
}

inline void serviceSteppers() {
  // X/Y için yumuşak sınırlayıcı uygula
  applySoftLimiter(stepX, VX_MAX, AX);
  applySoftLimiter(stepY, VY_MAX, AY);

  // Motorları akıt
  stepX.run();
  stepY.run();
  stepZ.run();
  stepG.run();
}

/* ====== Non-blocking Seri Okuma ====== */
void readSerialNonBlocking() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      cmdBuf.trim();
      if (cmdBuf.length() > 0) handleCommand(cmdBuf);
      cmdBuf = "";
    } else {
      cmdBuf += c;
      if (cmdBuf.length() > 64) cmdBuf = ""; // güvenlik
    }
    serviceSteppers(); // okurken de akıt
  }
}

/* ====== Yardımcılar ====== */
void jog(AccelStepper& m, long delta) {
  // Artımlı hedef: mevcut hedefe delta ekle
  m.move(m.distanceToGo() + delta);
}

bool allIdle() {
  return stepX.distanceToGo() == 0 && stepY.distanceToGo() == 0 && stepZ.distanceToGo() == 0 && stepG.distanceToGo() == 0;
}

void waitSync() {
  // Tüm eksenler hedefe varana kadar çalıştır
  while (!allIdle()) {
    serviceSteppers();
  }
}

void handleCommand(String cmd) {
  cmd.toUpperCase();

  // —— Jog komutları ——
  if      (cmd == "X+") { jog(stepX, +STEP_DEFAULT_XY); Serial.println("ok"); }
  else if (cmd == "X-") { jog(stepX, -STEP_DEFAULT_XY); Serial.println("ok"); }
  else if (cmd == "Y+") { jog(stepY, +STEP_DEFAULT_XY); Serial.println("ok"); }
  else if (cmd == "Y-") { jog(stepY, -STEP_DEFAULT_XY); Serial.println("ok"); }
  else if (cmd == "Z+") { jog(stepZ, +STEP_DEFAULT_Z);  Serial.println("ok"); }
  else if (cmd == "Z-") { jog(stepZ, -STEP_DEFAULT_Z);  Serial.println("ok"); }
  else if (cmd == "GOPEN")  { jog(stepG, +STEP_DEFAULT_G); Serial.println("ok"); }
  else if (cmd == "GCLOSE") { jog(stepG, -STEP_DEFAULT_G); Serial.println("ok"); }

  // —— Satır senkronu ——
  else if (cmd == "SYNC") {
    waitSync();
    Serial.println("done");
  }

  // —— Canlı parametre ayarları ——
  else if (cmd.startsWith("SPEED ")) { setParam(cmd.substring(6), true);  }
  else if (cmd.startsWith("ACCEL ")) { setParam(cmd.substring(6), false); }

  // STEP XY 250 | STEP Z 40 | STEP G 60
  else if (cmd.startsWith("STEP "))  { setStepSize(cmd.substring(5));     }

  // ENABLE ON/OFF
  else if (cmd == "ENABLE ON")  { enableDrivers(true);  Serial.println("ok"); }
  else if (cmd == "ENABLE OFF") { enableDrivers(false); Serial.println("ok"); }

  // Yumuşak yaklaşım parametrelerini canlı ayarlama
  else if (cmd.startsWith("SCURVE ")) {
    long d = cmd.substring(7).toInt();
    if (d >= 50 && d <= 5000) { SCURVE_DIST = d; Serial.println("ok"); }
    else { Serial.println("err:value"); }
  } else if (cmd.startsWith("SOFT ")) {
    float f = cmd.substring(5).toFloat();
    if (f >= 0.25f && f <= 0.8f) { SOFT_MIN_FRAC = f; Serial.println("ok"); }
    else { Serial.println("err:value"); }
  }

  else if (cmd == "HELP") { printHelp(); }
  else { Serial.println("err:unknown"); }
}

void setParam(String rest, bool isSpeed){
  rest.trim();
  if (rest.length() < 1) { Serial.println("err:param"); return; }

  char axis = rest.charAt(0);
  long value = rest.substring(1).toInt();
  if (value <= 0) { Serial.println("err:value"); return; }

  AccelStepper* m = nullptr;
  if(axis=='X') m=&stepX;
  else if(axis=='Y') m=&stepY;
  else if(axis=='Z') m=&stepZ;
  else if(axis=='G') m=&stepG;

  if(!m){ Serial.println("err:param"); return; }

  if(isSpeed)  {
    m->setMaxSpeed(value);
    if (axis=='X') VX_MAX = value;
    if (axis=='Y') VY_MAX = value;
    if (axis=='Z') VZ_MAX = value;
    if (axis=='G') VG_MAX = value;
  } else {
    m->setAcceleration(value);
    if (axis=='X') AX = value;
    if (axis=='Y') AY = value;
    if (axis=='Z') AZ = value;
    if (axis=='G') AG = value;
  }

  Serial.println("ok");
}

void setStepSize(String rest) {
  rest.trim();
  int sp = rest.indexOf(' ');
  if (sp <= 0) { Serial.println("err:step"); return; }
  String a = rest.substring(0, sp);
  long   v = rest.substring(sp + 1).toInt();
  if (v <= 0) { Serial.println("err:value"); return; }

  if (a == "XY") {
    STEP_DEFAULT_XY = (int)v;
  } else if (a == "Z") {
    STEP_DEFAULT_Z = (int)v;
  } else if (a == "G") {
    STEP_DEFAULT_G = (int)v;
  } else {
    Serial.println("err:axis");
    return;
  }
  Serial.println("ok");
}

void enableDrivers(bool on) {
  if (on) {
    stepX.enableOutputs();
    stepY.enableOutputs();
    stepZ.enableOutputs();
    stepG.enableOutputs();
  } else {
    stepX.disableOutputs();
    stepY.disableOutputs();
    stepZ.disableOutputs();
    stepG.disableOutputs();
  }
}

void printHelp() {
  Serial.println(F("CMDS: X+ X- Y+ Y- Z+ Z- GOPEN GCLOSE SYNC"));
  Serial.println(F("      SPEED <AXIS><val> | ACCEL <AXIS><val> (X/Y/Z/G)"));
  Serial.println(F("      STEP XY <n> | STEP Z <n> | STEP G <n>"));
  Serial.println(F("      SCURVE <steps> | SOFT <0.25..0.80> | ENABLE ON|OFF"));
}
