* longhaul drive measurement: sg13cmos5l_buf_4
* One pre-driver copy of sg13cmos5l_buf_4 drives two copies, loaded with 4*Cin and 16*Cin.
* Pre-driver input: ideal full-swing ramp of 3e-11 s; non-inverting.
* Comment lines are documentation only; the drive cache key ignores them.
.option TEMP=125
.lib <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/ngspice/models/cornerMOSlv.lib mos_ss
.include "<ROOT>/src/longhaul/demo/ihp-sg13cmos5l/lpe/sg13cmos5l_buf_4.spice"
VDD vdd 0 1.08
VIN pre 0 PWL(0 0 1e-09 0 1.03e-09 1.08 1e-08 1.08 1.003e-08 0 2e-08 0)
XP in pre vdd 0 sg13cmos5l_buf_4
X1 out1 in vdd 0 sg13cmos5l_buf_4
X2 out2 in vdd 0 sg13cmos5l_buf_4
C1 out1 0 1.451404e-14
C2 out2 0 5.805616e-14
.tran 1p 2e-08 0 1p
* Saved signals: every node and current a measurement or the waveform reads.
.option probe
.probe tran v(in) v(out1) v(out2)
* Measurements: longhaul evaluates these in Python from the saved waveforms (PSF);
* they are listed here in ngspice meas syntax for reference only:
*   meas tran in_rise when v(in)=0.54 rise=1
*   meas tran in_fall when v(in)=0.54 fall=1
*   meas tran o1_rise when v(out1)=0.54 rise=1
*   meas tran o1_fall when v(out1)=0.54 fall=1
*   meas tran o2_rise when v(out2)=0.54 rise=1
*   meas tran o2_fall when v(out2)=0.54 fall=1
* Print 12 significant digits, so the Python measurements match ngspice's.
simulator lang=spectre
lhopts options precision="%.12g"
simulator lang=spice
.end
