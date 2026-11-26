import { BarChart, LineChart } from "echarts/charts";
import { AriaComponent, DataZoomComponent, GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import { init, use } from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useRef } from "react";

use([LineChart,BarChart,AriaComponent,GridComponent,LegendComponent,TooltipComponent,DataZoomComponent,CanvasRenderer]);

export default function ReportChart({title,labels,series,percent=false,bar=false}:{title:string;labels:string[];
  series:{name:string;values:(number|null)[]}[];percent?:boolean;bar?:boolean}) {
  const ref=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if(!ref.current || !labels.length)return;
    const el=ref.current;
    const chart=init(el);
    function draw() {
      const css=getComputedStyle(el);
      const value=(n:number)=>percent ? (n*100).toLocaleString("zh-CN",{maximumFractionDigits:2})+"%" : n.toLocaleString("zh-CN",{maximumFractionDigits:4});
      const colors=["--chart-1","--chart-2","--chart-categorical-8","--chart-categorical-10","--chart-categorical-4"].map(token=>css.getPropertyValue(token).trim());
      chart.setOption({animation:false,aria:{enabled:true,label:{description:title}},color:colors,textStyle:{fontFamily:css.fontFamily,color:css.getPropertyValue("--muted-foreground")},
        tooltip:{trigger:"axis",renderMode:"richText",valueFormatter:(n:number|null)=>n==null?"—":value(n)},
        legend:{top:0,left:0,textStyle:{color:css.getPropertyValue("--muted-foreground")}},
        grid:{left:8,top:48,right:12,bottom:12,containLabel:true},
        xAxis:{type:"category",boundaryGap:bar,data:labels,axisLabel:{hideOverlap:true},axisLine:{lineStyle:{color:css.getPropertyValue("--muted-foreground")}}},
        yAxis:{type:"value",axisLabel:{formatter:value},splitLine:{lineStyle:{type:"dashed",color:css.getPropertyValue("--border")}}},
        dataZoom:bar?[]:[{type:"inside",filterMode:"none"}],
        series:series.map((s,index)=>({name:s.name,type:bar?"bar":"line",showSymbol:s.values.filter(n=>n!=null).length===1,
          connectNulls:false,lineStyle:{width:2,type:index===1?"dashed":"solid"},data:s.values}))});
    }
    draw();
    const resize=new ResizeObserver(()=>chart.resize());resize.observe(el);
    const theme=new MutationObserver(draw);theme.observe(document.body,{attributes:true,attributeFilter:["data-console-theme"]});
    return ()=>{theme.disconnect();resize.disconnect();chart.dispose();};
  },[title,labels,series,percent,bar]);
  return labels.length ? <div ref={ref} role="img" aria-label={title} className="console-report-chart" /> : <p className="text-muted-foreground">区间内没有可绘制的数据。</p>;
}
