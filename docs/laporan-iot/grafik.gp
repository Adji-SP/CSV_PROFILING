set terminal pdfcairo enhanced font "Arial,10" size 16cm,15cm
set output "gbr/replay.pdf"
set datafile missing "NA"
set grid ytics lc rgb "#dedede"
set border 3
set tics nomirror
set style line 1 lc rgb "#20252b" lw 1.4 pt 7 ps 0.35
unset key
set multiplot layout 4,1 margins 0.15,0.97,0.10,0.97 spacing 0.0,0.09
set xrange [1:*]
set xtics 20
set format x ""
set yrange [0:110]
set ylabel "Confidence (%)"
plot "dat/replay.dat" using 1:2 with lines ls 1
set autoscale y
set ylabel "Inferensi (ms)"
plot "dat/replay.dat" using 1:3 with lines ls 1
set ylabel "Free heap (KiB)"
plot "dat/replay.dat" using 1:($4/1024) with lines ls 1
set ylabel "Galat (ppm)"
set format x "%g"
set xlabel "Urutan sampel replay"
plot "dat/replay.dat" using 1:5 with lines ls 1
unset multiplot
unset output
