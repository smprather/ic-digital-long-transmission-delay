* longhaul sg13cmos5l_buf_4 x3 L=5000um rise input
.control
set num_threads=1
pre_osdi <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/osdi/psp103.osdi
pre_osdi <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/osdi/psp103_nqs.osdi
.endc
.option TEMP=125
.lib <ROOT>/src/longhaul/demo/ihp-sg13cmos5l/ngspice/models/cornerMOSlv.lib mos_ss
.include "<ROOT>/src/longhaul/demo/ihp-sg13cmos5l/lpe/sg13cmos5l_buf_4.spice"
VDD vdd 0 1.08
VSENSE vdd vdd_r 0
VDDL vddl 0 1.08
VSENSEL vddl vddl_r 0
VIN in 0 PWL(0 0 1e-10 0 9.33333e-10 1.08)
Rvp1 vdd_r vp1 50
Rvg1 vg1 0 50
X1 o1 in vp1 vg1 sg13cmos5l_buf_4
Rup1 o1 w1_0 60
Ca1_0 w1_0 0 6.187500e-14
Cb1_0 w1_1 0 6.187500e-14
R1_0 w1_0 w1_1 144.149
Ca1_1 w1_1 0 6.187500e-14
Cb1_1 w1_2 0 6.187500e-14
R1_1 w1_1 w1_2 144.149
Ca1_2 w1_2 0 6.187500e-14
Cb1_2 w1_3 0 6.187500e-14
R1_2 w1_2 w1_3 144.149
Ca1_3 w1_3 0 6.187500e-14
Cb1_3 w1_4 0 6.187500e-14
R1_3 w1_3 w1_4 144.149
Ca1_4 w1_4 0 6.187500e-14
Cb1_4 w1_5 0 6.187500e-14
R1_4 w1_4 w1_5 144.149
Ca1_5 w1_5 0 6.187500e-14
Cb1_5 w1_6 0 6.187500e-14
R1_5 w1_5 w1_6 144.149
Ca1_6 w1_6 0 6.187500e-14
Cb1_6 w1_7 0 6.187500e-14
R1_6 w1_6 w1_7 144.149
Ca1_7 w1_7 0 6.187500e-14
Cb1_7 w1_8 0 6.187500e-14
R1_7 w1_7 w1_8 144.149
Rdn1 w1_8 p1 60
Rvp2 vdd_r vp2 50
Rvg2 vg2 0 50
X2 o2 p1 vp2 vg2 sg13cmos5l_buf_4
Rup2 o2 w2_0 60
Ca2_0 w2_0 0 6.187500e-14
Cb2_0 w2_1 0 6.187500e-14
R2_0 w2_0 w2_1 144.149
Ca2_1 w2_1 0 6.187500e-14
Cb2_1 w2_2 0 6.187500e-14
R2_1 w2_1 w2_2 144.149
Ca2_2 w2_2 0 6.187500e-14
Cb2_2 w2_3 0 6.187500e-14
R2_2 w2_2 w2_3 144.149
Ca2_3 w2_3 0 6.187500e-14
Cb2_3 w2_4 0 6.187500e-14
R2_3 w2_3 w2_4 144.149
Ca2_4 w2_4 0 6.187500e-14
Cb2_4 w2_5 0 6.187500e-14
R2_4 w2_4 w2_5 144.149
Ca2_5 w2_5 0 6.187500e-14
Cb2_5 w2_6 0 6.187500e-14
R2_5 w2_5 w2_6 144.149
Ca2_6 w2_6 0 6.187500e-14
Cb2_6 w2_7 0 6.187500e-14
R2_6 w2_6 w2_7 144.149
Ca2_7 w2_7 0 6.187500e-14
Cb2_7 w2_8 0 6.187500e-14
R2_7 w2_7 w2_8 144.149
Rdn2 w2_8 p2 60
Rvp3 vdd_r vp3 50
Rvg3 vg3 0 50
X3 o3 p2 vp3 vg3 sg13cmos5l_buf_4
Rup3 o3 w3_0 60
Ca3_0 w3_0 0 6.187500e-14
Cb3_0 w3_1 0 6.187500e-14
R3_0 w3_0 w3_1 144.149
Ca3_1 w3_1 0 6.187500e-14
Cb3_1 w3_2 0 6.187500e-14
R3_1 w3_1 w3_2 144.149
Ca3_2 w3_2 0 6.187500e-14
Cb3_2 w3_3 0 6.187500e-14
R3_2 w3_2 w3_3 144.149
Ca3_3 w3_3 0 6.187500e-14
Cb3_3 w3_4 0 6.187500e-14
R3_3 w3_3 w3_4 144.149
Ca3_4 w3_4 0 6.187500e-14
Cb3_4 w3_5 0 6.187500e-14
R3_4 w3_4 w3_5 144.149
Ca3_5 w3_5 0 6.187500e-14
Cb3_5 w3_6 0 6.187500e-14
R3_5 w3_5 w3_6 144.149
Ca3_6 w3_6 0 6.187500e-14
Cb3_6 w3_7 0 6.187500e-14
R3_6 w3_6 w3_7 144.149
Ca3_7 w3_7 0 6.187500e-14
Cb3_7 w3_8 0 6.187500e-14
R3_7 w3_7 w3_8 144.149
Rdn3 w3_8 p3 60
RvpL vddl_r vpL 50
RvgL vgL 0 50
XL eo p3 vpL vgL sg13cmos5l_buf_4
.nodeset v(o1)=0
.nodeset v(o2)=0
.nodeset v(o3)=0
.nodeset v(eo)=0
.tran 10p 2.29733e-08 0 10p
.control
run
meas tran tr_1 trig v(p1) val=0.216 rise=1 targ v(p1) val=0.864 rise=1
meas tran tr_2 trig v(p2) val=0.216 rise=1 targ v(p2) val=0.864 rise=1
meas tran tr_3 trig v(p3) val=0.216 rise=1 targ v(p3) val=0.864 rise=1
meas tran delay trig v(in) val=0.54 rise=1 targ v(p3) val=0.54 rise=1
meas tran d_1 trig v(in) val=0.54 rise=1 targ v(p1) val=0.54 rise=1
meas tran d_2 trig v(p1) val=0.54 rise=1 targ v(p2) val=0.54 rise=1
meas tran d_3 trig v(p2) val=0.54 rise=1 targ v(p3) val=0.54 rise=1
meas tran t_settle when v(p3)=1.0692 rise=1
meas tran i_init avg i(vsense) from=0 to=100p
meas tran q_route integ i(vsense) from=100p to=$&t_settle
meas tran irs_1 when v(in)=0.108 rise=1
meas tran ire_1 when v(o1)=0.81 rise=1
meas tran irp_1 avg v(vp1) from=$&irs_1 to=$&ire_1
meas tran irg_1 avg v(vg1) from=$&irs_1 to=$&ire_1
meas tran irs_2 when v(p1)=0.108 rise=1
meas tran ire_2 when v(o2)=0.81 rise=1
meas tran irp_2 avg v(vp2) from=$&irs_2 to=$&ire_2
meas tran irg_2 avg v(vg2) from=$&irs_2 to=$&ire_2
meas tran irs_3 when v(p2)=0.108 rise=1
meas tran ire_3 when v(o3)=0.81 rise=1
meas tran irp_3 avg v(vp3) from=$&irs_3 to=$&ire_3
meas tran irg_3 avg v(vg3) from=$&irs_3 to=$&ire_3
set wr_singlescale
set wr_vecnames
wrdata rise_wave_full.dat v(in) v(p3)
.endc
.end
