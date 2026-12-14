* longhaul sg13cmos5l_buf_8 x2 L=5000um fall input
.control
set num_threads=1
pre_osdi <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/osdi/psp103.osdi
pre_osdi <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/osdi/psp103_nqs.osdi
.endc
.option TEMP=125
.lib <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/ngspice/models/cornerMOSlv.lib mos_ss
.include "<ROOT>/src/longhaul/demo/ihp-sg13cmos5l/lpe/sg13cmos5l_buf_8.spice"
VDD vdd 0 1.08
VSENSE vdd vdd_r 0
VDDL vddl 0 1.08
VSENSEL vddl vddl_r 0
VIN in 0 PWL(0 1.08 1e-10 1.08 1.76667e-09 0)
Rvp1 vdd_r vp1 50
Rvg1 vg1 0 50
X1 o1 in vp1 vg1 sg13cmos5l_buf_8
Rup1 o1 w1_0 60
Ca1_0 w1_0 0 9.281250e-14
Cb1_0 w1_1 0 9.281250e-14
R1_0 w1_0 w1_1 216.224
Ca1_1 w1_1 0 9.281250e-14
Cb1_1 w1_2 0 9.281250e-14
R1_1 w1_1 w1_2 216.224
Ca1_2 w1_2 0 9.281250e-14
Cb1_2 w1_3 0 9.281250e-14
R1_2 w1_2 w1_3 216.224
Ca1_3 w1_3 0 9.281250e-14
Cb1_3 w1_4 0 9.281250e-14
R1_3 w1_3 w1_4 216.224
Ca1_4 w1_4 0 9.281250e-14
Cb1_4 w1_5 0 9.281250e-14
R1_4 w1_4 w1_5 216.224
Ca1_5 w1_5 0 9.281250e-14
Cb1_5 w1_6 0 9.281250e-14
R1_5 w1_5 w1_6 216.224
Ca1_6 w1_6 0 9.281250e-14
Cb1_6 w1_7 0 9.281250e-14
R1_6 w1_6 w1_7 216.224
Ca1_7 w1_7 0 9.281250e-14
Cb1_7 w1_8 0 9.281250e-14
R1_7 w1_7 w1_8 216.224
Rdn1 w1_8 p1 60
Rvp2 vdd_r vp2 50
Rvg2 vg2 0 50
X2 o2 p1 vp2 vg2 sg13cmos5l_buf_8
Rup2 o2 w2_0 60
Ca2_0 w2_0 0 9.281250e-14
Cb2_0 w2_1 0 9.281250e-14
R2_0 w2_0 w2_1 216.224
Ca2_1 w2_1 0 9.281250e-14
Cb2_1 w2_2 0 9.281250e-14
R2_1 w2_1 w2_2 216.224
Ca2_2 w2_2 0 9.281250e-14
Cb2_2 w2_3 0 9.281250e-14
R2_2 w2_2 w2_3 216.224
Ca2_3 w2_3 0 9.281250e-14
Cb2_3 w2_4 0 9.281250e-14
R2_3 w2_3 w2_4 216.224
Ca2_4 w2_4 0 9.281250e-14
Cb2_4 w2_5 0 9.281250e-14
R2_4 w2_4 w2_5 216.224
Ca2_5 w2_5 0 9.281250e-14
Cb2_5 w2_6 0 9.281250e-14
R2_5 w2_5 w2_6 216.224
Ca2_6 w2_6 0 9.281250e-14
Cb2_6 w2_7 0 9.281250e-14
R2_6 w2_6 w2_7 216.224
Ca2_7 w2_7 0 9.281250e-14
Cb2_7 w2_8 0 9.281250e-14
R2_7 w2_7 w2_8 216.224
.nodeset v(o1)=1.08
.nodeset v(o2)=1.08
.tran 10p 5e-09 0 10p
.control
run
meas tran tr_1 trig v(p1) val=0.864 fall=1 targ v(p1) val=0.216 fall=1
meas tran tr_2 trig v(w2_8) val=0.864 fall=1 targ v(w2_8) val=0.216 fall=1
meas tran delay trig v(in) val=0.54 fall=1 targ v(w2_8) val=0.54 fall=1
meas tran d_1 trig v(in) val=0.54 fall=1 targ v(p1) val=0.54 fall=1
meas tran d_2 trig v(p1) val=0.54 fall=1 targ v(w2_8) val=0.54 fall=1
meas tran t_settle when v(w2_8)=0.0108 fall=1
meas tran i_init avg i(vsense) from=0 to=100p
meas tran q_route integ i(vsense) from=100p to=$&t_settle
meas tran irs_1 when v(in)=0.972 fall=1
meas tran ire_1 when v(o1)=0.27 fall=1
meas tran irp_1 avg v(vp1) from=$&irs_1 to=$&ire_1
meas tran irg_1 avg v(vg1) from=$&irs_1 to=$&ire_1
meas tran irs_2 when v(p1)=0.972 fall=1
meas tran ire_2 when v(o2)=0.27 fall=1
meas tran irp_2 avg v(vp2) from=$&irs_2 to=$&ire_2
meas tran irg_2 avg v(vg2) from=$&irs_2 to=$&ire_2
set wr_singlescale
set wr_vecnames
wrdata fall_wave_full.dat v(in) v(w2_8)
.endc
.end
